import threading
import time
from typing import Callable, Optional

from soniox import SonioxClient
from soniox.errors import SonioxRealtimeError
from soniox.types import RealtimeSTTConfig

from main import SAMPLE_RATE, CHUNK_FRAMES, SOURCE_LANGS, iter_audio_chunks


# ── Soniox constants ──────────────────────────────────────────────────────────

SONIOX_MODEL = "stt-rt-v6"

# Soniox errors that retrying can't fix: the session stops and prints one
# `[Fatal]` line, which the control panel shows to the operator. Keyed on
# `error_type` (stable across releases, per Soniox). Anything else (timeouts,
# 429 limits, 5xx, max duration) is retried with a new stream as before.
_BUDGET = ("The Soniox account is out of credit or has hit its monthly budget. "
           "Top it up or raise the limit in the Soniox Console.")
FATAL_ERRORS = {
    "unauthenticated": "Soniox rejected the API key. Check SONIOX_API_KEY in the .env file.",
    "permission_denied": ("The Soniox API key isn't allowed to do real-time transcription. "
                          "Check the key's permissions in the Soniox Console."),
    "organization_balance_exhausted": _BUDGET,
    "organization_monthly_budget_exhausted": _BUDGET,
    "project_monthly_budget_exhausted": _BUDGET,
    "model_not_available": (f"Soniox no longer offers the model {SONIOX_MODEL}. "
                            "Update SONIOX_MODEL in transcribe_soniox.py."),
    # Fatal only before the stream's first tokens (see the receive loop).
    "invalid_request": "Soniox rejected the session settings.",
}
# Fallback for an error frame without `error_type`.
FATAL_CODES = {401: "unauthenticated", 402: "organization_balance_exhausted",
               403: "permission_denied"}
NO_AUDIO_MSG = "No audio came from the selected input device. Check the device and try again."

# The translation target that marks phrase boundaries, unless it is spoken in
# the session. Chosen by test, not by list order: in 2026-12 tests on recorded
# sermons no other pivot did better. `zh` and `ja` cut Korean into shorter
# phrases, but blind-judged caption quality clearly dropped.
DEFAULT_PIVOT = "af"

# Every language Soniox can translate into, sorted by code
# (docs.soniox.com/translation/supported-languages, checked 2026-12-03).
# Only a fallback list for when DEFAULT_PIVOT is spoken.
SONIOX_TRANSLATION_LANGS = (
    "af", "ar", "az", "be", "bg", "bn", "bs", "ca", "cs", "cy", "da", "de",
    "el", "en", "es", "et", "eu", "fa", "fi", "fr", "gl", "gu", "he", "hi",
    "hr", "hu", "id", "it", "ja", "kk", "kn", "ko", "lt", "lv", "mk", "ml",
    "mr", "ms", "nl", "no", "pa", "pl", "pt", "ro", "ru", "sk", "sl", "sq",
    "sr", "sv", "sw", "ta", "te", "th", "tl", "tr", "uk", "ur", "vi", "zh",
)


def pick_pivot(spoken: list[str]) -> str:
    """The translation target that marks phrase boundaries: DEFAULT_PIVOT,
    or if that is spoken, the first Soniox language by code that isn't.

    The pivot must not be spoken: speech already in the target language gets
    no translation tokens, so it would never release a phrase.
    """
    if DEFAULT_PIVOT not in spoken:
        return DEFAULT_PIVOT
    for code in SONIOX_TRANSLATION_LANGS:
        if code not in spoken:
            return code
    raise ValueError("Every Soniox translation language is spoken; no pivot left.")


# ── Soniox Config ─────────────────────────────────────────────────────────────

TERMS_KO = ["하나님", "예수님", "성령", "아멘", "목사님", "집사님", "장로님", "권사님", "전도사님",
            "그루터기 교회"]
TERMS_EN = ["God", "Jesus", "Holy Spirit", "amen", "Pastor", "Remnant Church"]
TERMS_ES = ["Dios", "Jesús", "Cristo", "Espíritu Santo", "amén", "Pastor", "hermano", "hermana", "iglesia"]

SOURCE_TERMS = {
    "ko":    TERMS_KO + TERMS_EN,
    "en":    TERMS_EN,
    "es":    TERMS_ES + TERMS_EN,
    "multi": TERMS_KO + TERMS_EN + TERMS_ES,
}

SOURCE_CONTEXT = {
    "ko":    ("Korean church sermon",
              "Live Korean church sermon with occasional English, with a pastor preaching to the congregation."),
    "en":    ("English church sermon",
              "Live English church sermon with a pastor preaching to the congregation."),
    "es":    ("Spanish church sermon",
              "Live Spanish church sermon with occasional English, with a pastor preaching to the congregation."),
    "multi": ("Multilingual church sermon",
              "Live multilingual church sermon in Korean, English, and Spanish, with a pastor preaching to the congregation."),
}


def build_soniox_config(source: str) -> RealtimeSTTConfig:
    """Build the Soniox real-time STT session config. (The SDK sends the API
    key in the handshake's Authorization header, not in this config.)

    `translation.target_language` is the pivot from pick_pivot(). Soniox
    translation tokens are used only as a phrase-boundary gating signal; the
    translated text is discarded.
    """
    topic, text = SOURCE_CONTEXT[source]
    return RealtimeSTTConfig(
        model=SONIOX_MODEL,
        audio_format="pcm_s16le",
        sample_rate=SAMPLE_RATE,
        num_channels=1,
        language_hints=SOURCE_LANGS[source],
        language_hints_strict=True,
        enable_language_identification=True,
        enable_endpoint_detection=True,
        # A dropped connection continues the same stream (missed audio is
        # resent) instead of starting a new one. idle_timeout_ms stays at its
        # default (20 s), which is also how long a drop can be ridden out.
        enable_reconnect=True,
        translation={
            "type": "one_way",
            "target_language": pick_pivot(SOURCE_LANGS[source]),
        },
        context={
            "general": [
                {"key": "domain", "value": "Religion"},
                {"key": "topic", "value": topic},
                # Official name in both languages, so the church name is
                # transcribed as spoken rather than as a similar-sounding word.
                {"key": "organization", "value": "Remnant Church (그루터기 교회)"},
            ],
            "text": text,
            "terms": SOURCE_TERMS[source],
        },
    )


# ── Token Rendering ───────────────────────────────────────────────────────────


def render_tokens(final_tokens: list[dict]) -> str:
    """Convert Soniox tokens into a readable transcript, interleaving [xx] tags
    on language changes."""
    text_parts: list[str] = []
    current_language: Optional[str] = None

    for token in final_tokens:
        text = token["text"]
        if text == "<end>":
            continue
        language = token.get("language")
        is_translation = token.get("translation_status") == "translation"

        if language is not None and language != current_language:
            if text_parts and not text_parts[-1].endswith(" "):
                text_parts.append(" ")
            current_language = language
            prefix = "[Translation] " if is_translation else ""
            text_parts.append(f"{prefix}[{current_language}] ")
            text = text.lstrip()

        text_parts.append(text)

    return "".join(text_parts)


# ── Transcriber ───────────────────────────────────────────────────────────────


class Transcriber:
    """Soniox real-time transcription backend.

    Owns the websocket session, audio pump, and recv/gating loop. Each
    finalized phrase is emitted via the on_phrase(text) callback; the
    [lang] prefix from render_tokens is preserved so the orchestrator can
    fan out the source text to every translation worker unchanged.
    """

    def __init__(self, source: str, api_key: str):
        self.source = source
        self.api_key = api_key

    def run(self, device_index: int, on_phrase: Callable[[str], None],
            stop_event: threading.Event,
            on_tokens: Optional[Callable[[list[dict]], None]] = None) -> None:
        """`on_tokens`, if given, receives each phrase's spoken tokens with
        wall-clock `abs_start_ms`/`abs_end_ms` (epoch ms) added — Soniox's own
        start_ms/end_ms restart at 0 on every new stream, so they can't place a
        token on the session timeline by themselves."""
        config = build_soniox_config(self.source)

        # Accumulated token state — preserved across new streams so nothing
        # already finalized is lost if a stream can't be continued.
        final_tokens: list[dict] = []
        final_translation_tokens: list[dict] = []
        prev_final_count = 0
        prev_translation_count = 0

        RECONNECT_DELAY = 2   # seconds to wait before opening a new stream
        MAX_RECONNECTS = 10   # give up after this many consecutive failures

        consecutive_failures = 0

        def emit_tokens(tokens: list[dict]) -> None:
            if on_tokens is None or not tokens:
                return
            try:
                on_tokens(tokens)
            except Exception as e:  # a transcript problem must never stop captions
                print(f"[Transcript] write error: {e}")

        with SonioxClient(api_key=self.api_key) as client:
            while not stop_event.is_set():
                audio_thread: Optional[threading.Thread] = None
                try:
                    print(f"Connecting to Soniox{'(reconnecting)' if consecutive_failures else ''}...")
                    # One connect() is one Soniox stream. With enable_reconnect
                    # the SDK carries the stream across connection drops by
                    # itself; this loop only opens a new stream when it can't.
                    with client.realtime.stt.connect(config=config) as session:
                        consecutive_failures = 0  # reset on successful connect

                        # Wall-clock time of this stream's first audio byte:
                        # Soniox token times are offsets from it. Set once per
                        # stream (not per connection — audio resent after a
                        # drop belongs to the same stream), and by the pump
                        # before any token can come back.
                        audio_t0 = {"ms": None}
                        # Set if the device gave no audio at all before the pump
                        # ended (e.g. a bad device index): the error Soniox then
                        # sends is about the device, not our settings.
                        device_gave_nothing = threading.Event()
                        # Whether this stream has transcribed anything yet.
                        got_tokens = False

                        def audio_pump():
                            # Not send_bytes()/start_audio_thread(): they finish()
                            # on their own; we end audio only once stop_event (or
                            # the device) ends it.
                            chunks = iter_audio_chunks(device_index, SAMPLE_RATE,
                                                       CHUNK_FRAMES, stop_event)
                            try:
                                for chunk in chunks:
                                    if audio_t0["ms"] is None:
                                        audio_t0["ms"] = time.time() * 1000
                                    session.send_byte_chunk(chunk)
                            except SonioxRealtimeError:
                                return  # stream ended; the receive loop handles it
                            except Exception as e:
                                # The device failed (e.g. a bad index fails on
                                # open). Still end the audio below: the SDK's
                                # pings would otherwise keep a stream with no
                                # audio open forever, with no error.
                                print(f"[Audio] Input device error: {e}", flush=True)
                            finally:
                                chunks.close()  # release the mic now, not at GC
                            if audio_t0["ms"] is None and not stop_event.is_set():
                                device_gave_nothing.set()
                            try:
                                session.finish()
                            except Exception:
                                pass

                        audio_thread = threading.Thread(target=audio_pump, daemon=True)
                        audio_thread.start()

                        print("Session started. Speak into your microphone. Press Ctrl+C to stop.")

                        for event in session.receive_events():
                            if event.type == "reconnected":
                                print("[Soniox] Connection dropped — stream continued.")
                                continue

                            if event.error_code is not None or event.error_message is not None:
                                print(f"[Soniox] Error: {event.error_code} {event.error_type or ''}"
                                      f" - {event.error_message}")
                                kind = event.error_type or FATAL_CODES.get(event.error_code)
                                if kind == "invalid_request" and got_tokens:
                                    # Settings errors come at the start, before
                                    # any tokens. Later ones (e.g. "Received too
                                    # much audio data in total") may be cured by
                                    # a new stream, so retry as before.
                                    kind = None
                                if device_gave_nothing.is_set() and kind in ("invalid_request", None):
                                    # Soniox answers end-of-audio with "No audio
                                    # received"; retrying would just loop.
                                    print(f"[Fatal] {NO_AUDIO_MSG}", flush=True)
                                    stop_event.set()
                                elif kind in FATAL_ERRORS:
                                    print(f"[Fatal] {FATAL_ERRORS[kind]}", flush=True)
                                    stop_event.set()
                                break

                            got_tokens = got_tokens or bool(event.tokens)
                            for t in event.tokens:
                                token = t.model_dump(exclude_none=True)
                                if token.get("text"):
                                    if token.get("translation_status") == "translation":
                                        if token.get("is_final"):
                                            final_translation_tokens.append(token)
                                        continue
                                    if token.get("is_final"):
                                        if "start_ms" in token and audio_t0["ms"] is not None:
                                            token["abs_start_ms"] = audio_t0["ms"] + token["start_ms"]
                                            token["abs_end_ms"] = audio_t0["ms"] + token.get("end_ms", token["start_ms"])
                                        final_tokens.append(token)

                            # Phrase gate: a phrase is released when the pivot
                            # translation (pick_pivot) produces new final tokens.
                            if len(final_translation_tokens) != prev_translation_count:
                                new_tokens = final_tokens[prev_final_count:]
                                prev_final_count = len(final_tokens)
                                prev_translation_count = len(final_translation_tokens)
                                text = render_tokens(new_tokens)

                                print(f"[Transcription] {text}")
                                on_phrase(text)
                                emit_tokens([t for t in new_tokens if "abs_start_ms" in t])

                            if event.finished:
                                print("Session finished.")
                                if not stop_event.is_set():
                                    # Audio ended without a stop: the device
                                    # stopped delivering it.
                                    print("[Fatal] The audio input stopped. Check the device and start again.", flush=True)
                                    stop_event.set()
                                break
                        else:
                            # Events ended with no `finished`: the connection
                            # closed and the SDK couldn't continue the stream
                            # (e.g. it dropped before the reconnect token came).
                            if not stop_event.is_set():
                                print("[Soniox] Connection closed — reconnecting…")

                except KeyboardInterrupt:
                    print("\nInterrupted by user.")
                    stop_event.set()
                    break
                except SonioxRealtimeError as e:
                    # Connect failed, or a drop outlasted the reconnect window.
                    if stop_event.is_set():
                        break
                    cause = f" ({e.__cause__})" if e.__cause__ else ""
                    consecutive_failures += 1
                    if consecutive_failures >= MAX_RECONNECTS:
                        print(f"[Soniox] Failed to connect after {MAX_RECONNECTS} attempts: {e}{cause}")
                        stop_event.set()
                        break
                    print(f"[Soniox] Connection error ({consecutive_failures}/{MAX_RECONNECTS}): {e}{cause}")
                except Exception as e:
                    if stop_event.is_set():
                        break
                    print(f"[Soniox] Session error: {e} — reconnecting…")
                finally:
                    # The `with` has closed the session, so the pump's next send
                    # fails and it exits, releasing the mic before a new stream
                    # opens it again.
                    if audio_thread is not None:
                        audio_thread.join(timeout=2)

                if not stop_event.is_set():
                    print(f"[Soniox] Waiting {RECONNECT_DELAY}s before reconnect…")
                    stop_event.wait(RECONNECT_DELAY)

        # Words finalized after the last phrase gate (the tail of whatever was
        # being said at shutdown) never reach on_phrase; keep them in the
        # transcript anyway.
        emit_tokens([t for t in final_tokens[prev_final_count:] if "abs_start_ms" in t])
