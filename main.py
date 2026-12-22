import json
import os
import re
import shutil
import sys
import queue
import time
import threading
import argparse
import signal
import subprocess
import http.server
import importlib
from collections import deque
from typing import Callable, Optional
from urllib.parse import urlparse

# Static frontend assets for the caption viewer (see _CaptionHandler below).
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

# Suppress noisy thread exception tracebacks on Ctrl+C.
threading.excepthook = lambda args: None

import sounddevice as sd
from dotenv import load_dotenv

from transcript import SrtTranscript, TRANSCRIPTS_DIR


# ── Audio constants ───────────────────────────────────────────────────────────

SAMPLE_RATE = 16000
CHUNK_FRAMES = 1600  # 100ms at 16kHz


# ── Shared language constants ─────────────────────────────────────────────────

LANG_NAMES = {"ko": "Korean", "en": "English", "es": "Spanish"}

# Languages Soniox should hint for each --source. Strict hints.
SOURCE_LANGS = {
    "ko":    ["ko", "en"],
    "en":    ["en"],
    "es":    ["es", "en"],
    "multi": ["ko", "en", "es"],
}

# Fallback tag when render_tokens emits text with no [xx] language prefix
# (edge case: language_identification is enabled, so this rarely fires).
PRIMARY_SRC = {"ko": "ko", "en": "en", "es": "es", "multi": "en"}

# Matches [xx] tags render_tokens emits; stripped before Claude sees the text
# so embedded tags can't masquerade as the desired output prefix.
_LANG_TAG_RE = re.compile(r"\[[a-z]{2}\]\s*")

# Same tags, but capturing, for splitting a phrase into its per-language runs.
_LANG_SPLIT_RE = re.compile(r"\[([a-z]{2})\]")

# Hangul, kana and CJK ideographs pack more content per character than Latin
# script, so a raw character count would call a mostly-Korean phrase "English"
# as soon as it picks up a few Latin words. Counting them double keeps the
# comparison in phrase_lang_weights roughly fair across scripts.
_CJK_RE = re.compile(r"[\uac00-\ud7a3\u3040-\u30ff\u4e00-\u9fff]")


def _lang_weight(segment: str) -> int:
    return len(segment) + len(_CJK_RE.findall(segment))


def phrase_lang_weights(text: str, fallback: str) -> dict[str, int]:
    """Weight per spoken language in one render_tokens phrase.

    render_tokens interleaves [xx] tags wherever the speaker switches language
    mid-utterance, so a phrase is not necessarily monolingual. Untagged leading
    text is attributed to `fallback`.
    """
    parts = _LANG_SPLIT_RE.split(text)  # [pre, lang, run, lang, run, …]
    weights: dict[str, int] = {}
    lead = parts[0].strip()
    if lead:
        weights[fallback] = _lang_weight(lead)
    for i in range(1, len(parts), 2):
        run = parts[i + 1].strip()
        if run:
            weights[parts[i]] = weights.get(parts[i], 0) + _lang_weight(run)
    return weights


def dominant_lang(weights: dict[str, int], fallback: str) -> str:
    """The language a phrase (or a coalesced batch) is mostly in."""
    if not weights:
        return fallback
    return max(weights.items(), key=lambda kv: kv[1])[0]


# ── Prompt pieces (Claude zone) ───────────────────────────────────────────────

BIBLE_BY_TARGET = {
    "en": "English Standard Version (ESV)",
    "ko": "New Korean Revised Version (개역개정)",
    "es": "Reina-Valera 1960 (RVR1960)",
}

REGISTER_BY_TARGET = {
    "ko": " Use natural, formal polite speech (합쇼체/해요체) as is standard for sermon translation.",
    "en": "",
    "es": "",
}

# The sanctuary screens fit a limited number of characters, so a shorter
# rendering is preferred, but only as a tie-breaker among renderings that are
# already equally faithful, never as a reason to compress. Documented in README
# "Translation pipeline" so it can be lifted out cleanly: delete this constant
# and its use in build_prompt if testing shows it trading accuracy for brevity.
# (In the 2026-12 prompt tests, dropping it made Sonnet 5.5 pad captions.)
CONCISION_CLAUSE = (
    "Screen space is limited, so prefer the shortest rendering that keeps the "
    "full meaning, but never drop meaning for brevity. "
)

# The rolling context shows the model its own recent captions, so once a few
# of them are in quotation marks (e.g. a stretch of inner monologue) it tends
# to keep quoting the narration that follows, indefinitely. The second
# sentence breaks that loop: in the 2026-12 tests, starting from an unclosed
# multi-caption quote, the previous prompt quoted every later caption in 5 of 5
# runs, and with this clause only genuine quotations stayed quoted.
QUOTE_CLAUSE = (
    "Use quotation marks only around words the speaker is quoting (someone's "
    "speech or thoughts, or Scripture), never around the speaker's own "
    "narration. Each caption is punctuated on its own: when the speaker returns "
    "to narration, use no quotation marks, even if your recent captions were "
    "quoted. "
)

# Proper-noun / address preferences, keyed by (source, target).
# Religious nouns (하나님, Dios, etc.) live in the Soniox terms list; Claude
# translates them naturally without hints. This table is for proper nouns and
# address-form overrides specific to a direction pair.
#
# Church-specific proper nouns (official church name, pastor's name, other
# staff/ministries/buildings — anything with a non-literal official
# translation) come from CUSTOM_TERMS: a JSON array of {"ko": ..., "en": ...,
# "es": ...} objects (any subset of languages per entry), managed from the
# app's Settings window so adding one never requires a code change. Without
# any set, Claude just translates those words naturally (which may render a
# name literally, e.g. "Stump Church").
def _parse_custom_terms() -> list[dict]:
    raw = os.environ.get("CUSTOM_TERMS", "").strip()
    if not raw:
        return []
    try:
        terms = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(terms, list):
        return []
    return [t for t in terms if isinstance(t, dict)]


def _term_prefs(source: str, target: str) -> str:
    custom_terms = _parse_custom_terms()

    # ko/multi → en/es: 여러분-style address hint only applies here since a
    # Korean honorific never appears in en/es source speech.
    if source in ("ko", "multi") and target in ("en", "es"):
        everyone = "everyone" if target == "en" else "todos"
        parts = [f"여러분 → {everyone}"]
        for t in custom_terms:
            ko = str(t.get("ko", "")).strip()
            tgt_val = str(t.get(target, "")).strip()
            if ko and tgt_val:
                parts.append(f"{ko} → {tgt_val}")
        return "; ".join(parts) + "."

    # Anything targeting ko (including ko → ko passthrough) gets the reverse
    # hints, regardless of source.
    if target == "ko":
        parts = []
        for t in custom_terms:
            ko = str(t.get("ko", "")).strip()
            en = str(t.get("en", "")).strip()
            if ko and en:
                parts.append(f"{en} → {ko}")
        return "; ".join(parts) + "." if parts else ""

    return ""


def _article(phrase: str) -> str:
    """"a" or "an" for the phrase that follows.

    A vowel-letter test is enough for SOURCE_COMPOSITION's values ("English"
    is the only one needing "an"). It would be wrong for a word whose spelling
    and sound disagree — "a European", "an hour" — so revisit if one is ever
    added.
    """
    return "an" if phrase[:1].lower() in "aeiou" else "a"


SOURCE_COMPOSITION = {
    "ko":    "Korean (with occasional English)",
    "en":    "English",
    "es":    "Spanish (with occasional English)",
    "multi": "mixed Korean, English, and Spanish",
}

OUTLINE_WRAPPER = (
    "\n\n--- SERMON OUTLINE (CONTEXT ONLY) ---\n"
    "The following outline is provided for logical flow and topical context only. "
    "Do NOT use it to infer, complete, or reshape what the speaker actually says. "
    "If the spoken phrase contradicts, diverges from, or rhetorically opposes the "
    "outline, translate what is said literally. The outline is background knowledge, "
    "not a script.\n"
    "--- OUTLINE BEGINS ---\n"
    "{outline}\n"
    "--- OUTLINE ENDS ---"
)


# ── Helpers ───────────────────────────────────────────────────────────────────


def load_outline(path: str) -> str:
    """Read a UTF-8 sermon outline file. Fail loudly on any issue."""
    if not os.path.exists(path):
        raise RuntimeError(f"Outline file not found: {path}")
    if os.path.isdir(path):
        raise RuntimeError(f"Outline path is a directory, expected a file: {path}")
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except UnicodeDecodeError as e:
        raise RuntimeError(f"Outline file is not valid UTF-8: {path} ({e})")
    except OSError as e:
        raise RuntimeError(f"Could not read outline file: {path} ({e})")
    if not text.strip():
        raise RuntimeError(f"Outline file is empty: {path}")
    return text.strip()


def build_prompt(source: str, target: str, forceable: bool = False) -> str:
    """Assemble the live-translation system prompt for a (source, target) pair.

    Composed from piece dicts above — no per-combo hardcoded strings.

    `forceable` is set for slot-mode sessions, where TranslationWorker may
    re-send a [SKIP]ped fragment with a directive to translate it anyway. The
    unconditional promise that skipped fragments are prepended to the next
    phrase is false in that case, and leaving it in would put the directive in
    direct conflict with the system prompt. Off for every other session, so
    the ordinary path's prompt — and its cache entry — stay untouched.
    """
    # Tuned for Sonnet 5.5 (2026-12, replaying a recorded sermon, blind-judged).
    # Each line is here because removing it measurably hurt: without the
    # words-present line the model invents verbs for fragments, and without the
    # concision line it pads. Rules the model already followed unprompted
    # (caption text only, no language prefixes, the per-language filler
    # examples) were dropped.
    composition = SOURCE_COMPOSITION[source]
    tname = LANG_NAMES[target]
    prefs = _term_prefs(source, target)
    prefs_clause = f" Preferred terms: {prefs}" if prefs else ""
    # Without the "no verb or predicate" example, Sonnet 5.5 almost never
    # skips: it captions "So we" or "But this…" on their own, which happens
    # constantly live because Korean is verb-final. With it, it skips short
    # predicate-less fragments and still captions long ones right away.
    skip_clause = (
        "If a phrase is too incomplete or garbled to caption on its own, such as "
        "a fragment with no verb or predicate yet, reply exactly [SKIP] and it will "
        + ("usually be joined to the next phrase. Occasionally a phrase arrives "
           "marked as non-continuable, because the speaker changed language and "
           "nothing further will complete it; caption that one as it stands, "
           "however incomplete, rather than answering [SKIP]. "
           if forceable else
           "be joined to the next phrase. ")
    )
    return (
        f"You caption {_article(composition)} {composition} church sermon live "
        f"in {tname}, one phrase at a time. "
        "Earlier phrases and your captions for them are shown for context and "
        "are already on screen, so caption only the newest phrase and don't "
        "repeat words already captioned. "
        f"Keep segments already in {tname} as spoken, and translate the rest "
        f"into {tname}, even when the speaker restates something in another "
        "language. "
        "Omit hesitation fillers. "
        "Phrases often break mid-sentence: translate only the words present, "
        "without adding a verb or conclusion the speaker hasn't said yet. "
        f"{skip_clause}"
        f"{CONCISION_CLAUSE}"
        f"{QUOTE_CLAUSE}"
        f"Quote the Bible from the {BIBLE_BY_TARGET[target]}."
        f"{prefs_clause}"
        f"{REGISTER_BY_TARGET[target]}"
    )


# ── Web State ─────────────────────────────────────────────────────────────────

# Viewers poll /api/latest for the whole service, so the payload must stay
# bounded: keep only a recent window of lines plus a cumulative counter, and
# let clients track their position via the start/total indices in the response.
_WEB_LINES_MAX = 300

_web_state = {"lines": deque(maxlen=_WEB_LINES_MAX), "total": 0, "updated": 0}
_web_lock = threading.Lock()
_default_target_lang = "en"  # set in main() from the first --target
# Operator's current run, exposed read-only via GET /api/config so the viewer
# UI can validate a visitor's saved language against what's actually running.
_current_source = "ko"
_current_targets: list[str] = []
# Per-target prompt-cache outcome, filled in by _record_cache_status() after
# warmup and exposed on the same endpoint. A cache that was requested but
# never written is invisible from inside the session — the API ignores
# cache_control on a too-short prefix without erroring — so the control panel
# surfaces it from here.
_cache_status: list[dict] = []


def _encode_web_state() -> bytes:
    """Caller must hold _web_lock (except at import time)."""
    lines = list(_web_state["lines"])
    return json.dumps({
        "lines": lines,
        "start": _web_state["total"] - len(lines),
        "total": _web_state["total"],
        "updated": _web_state["updated"],
    }).encode()


# Pre-encoded /api/latest response, rebuilt once per appended line. Viewer
# polls just grab these bytes instead of re-serializing the state under
# _web_lock on every request, which would block the transcription/translation
# threads pushing new lines.
_web_json_cache = _encode_web_state()


def _update_web_state(kind: str, lang: str, text: str, src: Optional[str] = None):
    """kind='transcription' or 'translation', lang='en'/'ko'/'es'/…

    `src` is the language the phrase was *spoken* in, carried on translation
    lines only (on a transcription line `lang` already is the spoken language).
    The two-slot caption mode needs it to tell a real translation apart from a
    same-language passthrough — see the `slot` param in static/viewer.js.
    """
    global _web_json_cache
    line = {"kind": kind, "lang": lang, "text": text}
    if src:
        line["src"] = src
    with _web_lock:
        _web_state["lines"].append(line)
        _web_state["total"] += 1
        _web_state["updated"] = time.time()
        _web_json_cache = _encode_web_state()


def _get_web_state_json() -> bytes:
    with _web_lock:
        return _web_json_cache


def _get_config_json() -> bytes:
    return json.dumps({
        "source": _current_source,
        "targets": _current_targets,
        "default_target": _default_target_lang,
        "cache": _cache_status,
    }).encode()


def _push_to_web(kind: str, text: str, fallback_lang: str = "en",
                 src: Optional[str] = None):
    """Parse [lang] prefix from text and push to web state."""
    m = re.match(r"\[([a-z]{2})\]\s*", text)
    if m:
        lang = m.group(1)
        raw_text = text[m.end():]
    else:
        lang = fallback_lang
        raw_text = text
    # render_tokens also tags language changes *inside* a phrase, and those
    # inner tags are display noise — strip them so a mid-phrase switch never
    # paints a literal "[en]" on the projection. `lang` above keeps its
    # meaning: the language the phrase started in.
    raw_text = _LANG_TAG_RE.sub("", raw_text)
    if raw_text.strip():
        _update_web_state(kind, lang, raw_text.strip(), src)


# ── HTTP Server ───────────────────────────────────────────────────────────────
#
# The caption viewer's HTML/CSS/JS used to live inline here as a Python
# triple-quoted string (CAPTION_HTML). It has been extracted to
# static/viewer.html, static/viewer.css, and static/viewer.js so it can be
# edited as ordinary web files — no Python knowledge required to work on the
# frontend. _CaptionHandler below just serves those files plus two small JSON
# endpoints; it does no HTML templating of its own anymore.


class _CaptionHandler(http.server.BaseHTTPRequestHandler):
    def _serve_static_file(self, filename: str, content_type: str):
        """Serve a file from STATIC_DIR as-is. `filename` is always one of the
        hardcoded literals below (never derived from the request path), so
        there's no path-traversal surface to worry about here."""
        path = os.path.join(STATIC_DIR, filename)
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _serve_json(self, payload: bytes):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            if parsed.path == "/api/latest":
                self._serve_json(_get_web_state_json())
            elif parsed.path == "/api/config":
                self._serve_json(_get_config_json())
            elif parsed.path == "/":
                self._serve_static_file("viewer.html", "text/html; charset=utf-8")
            elif parsed.path == "/viewer.css":
                self._serve_static_file("viewer.css", "text/css; charset=utf-8")
            elif parsed.path == "/viewer.js":
                self._serve_static_file("viewer.js", "application/javascript; charset=utf-8")
            else:
                self.send_error(404)
        except BrokenPipeError:
            pass

    def log_message(self, format, *args):
        pass


def start_caption_server(port: int):
    # Threading: every phone in the congregation polls continuously; with a
    # single-threaded server one slow client stalls everyone else's captions.
    server = http.server.ThreadingHTTPServer(("", port), _CaptionHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


# ── Cloudflare Tunnel ─────────────────────────────────────────────────────────


def _resolve_cloudflared() -> str:
    """Locate the cloudflared binary.

    GUI-launched apps (e.g. the Automator control-panel app) inherit a minimal
    PATH from launchd that omits Homebrew's bin directory, so a bare
    "cloudflared" lookup raises FileNotFoundError even when it is installed. Fall
    back to the common Homebrew install locations before giving up.
    """
    found = shutil.which("cloudflared")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/cloudflared", "/usr/local/bin/cloudflared"):
        if os.path.exists(candidate):
            return candidate
    raise RuntimeError(
        "cloudflared not found on PATH or in /opt/homebrew/bin, /usr/local/bin. "
        "Install it (`brew install cloudflared`) or run with --no-tunnel."
    )


def tunnel_public_url(tunnel_name: str) -> Optional[str]:
    """Public URL served by a named tunnel, or None if it has no mapping.

    The name→URL mapping lives in tunnels.json rather than being hardcoded here
    so main.py, control_server.py and the control panel can't disagree about
    which host a tunnel fronts. An unmapped tunnel is not an error — it just
    means we can't advertise a remote URL for it.
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tunnels.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("tunnels", {}).get(tunnel_name)
    except (OSError, ValueError):
        return None


def start_cloudflare_tunnel(tunnel_name: str, port: int):
    """Launch cloudflared as a subprocess for a named tunnel."""
    cloudflared = _resolve_cloudflared()
    proc = subprocess.Popen(
        [cloudflared, "tunnel", "run", "--url", f"http://localhost:{port}", tunnel_name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc


# ── Audio ─────────────────────────────────────────────────────────────────────


def select_audio_device():
    """List available input devices and prompt the user to select one."""
    devices = sd.query_devices()
    input_devices = []
    for i, dev in enumerate(devices):
        if dev["max_input_channels"] > 0:
            input_devices.append((i, dev))

    if not input_devices:
        sys.exit("Error: No audio input devices found")

    print("Available audio input devices:")
    print("─" * 60)
    for idx, dev in input_devices:
        sr = dev["default_samplerate"]
        ch = dev["max_input_channels"]
        print(f"  [{idx}]  {dev['name']}  ({ch}ch, {sr:.0f}Hz)")
    print()

    while True:
        try:
            choice = input("Enter device index to use: ").strip()
            idx = int(choice)
            dev = sd.query_devices(idx)
            if dev["max_input_channels"] > 0:
                return idx, dev["name"]
            print("  That device has no input channels. Try again.")
        except (ValueError, sd.PortAudioError):
            print("  Invalid device index. Try again.")


def iter_audio_chunks(device_index: int, sample_rate: int, chunk_frames: int,
                      stop_event: threading.Event):
    """Yield raw int16 PCM chunks from the mic until stop_event fires.

    Pure mic-capture; transport is the caller's responsibility.
    """
    audio_queue: queue.Queue = queue.Queue()

    def callback(indata, frames, time_info, status):
        if status:
            print(f"  [Audio] {status}", file=sys.stderr)
        audio_queue.put(bytes(indata))

    stream = sd.RawInputStream(
        samplerate=sample_rate,
        blocksize=chunk_frames,
        device=device_index,
        dtype="int16",
        channels=1,
        callback=callback,
    )

    try:
        with stream:
            while not stop_event.is_set():
                try:
                    chunk = audio_queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                yield chunk
    except Exception:
        pass


# ── Translation Worker ────────────────────────────────────────────────────────


class TranslationWorker:
    """LLM-agnostic queue/[SKIP]/rolling-context shell for one target language.

    State per worker: rolling context window (own), `[SKIP]` pending-text
    buffer (own), input queue (own), and a backend (Claude/Gemini/etc.) that
    owns the actual translation API call, cache, and keepalive. The only
    external seam is the `on_translation(target, text, src_lang)` callback
    passed at construction — the callee decides how to surface the output
    (e.g. push to web state).
    """

    def __init__(self, backend, source: str, stop_event: threading.Event,
                 on_translation: Callable[[str, str, str], None],
                 split_on_lang_change: bool = False):
        self.backend = backend
        self.source = source
        self.stop_event = stop_event
        self.on_translation = on_translation
        self.inbox: queue.Queue[tuple[str, str]] = queue.Queue()  # (spoken lang, phrase)
        self.context: list[tuple[str, str]] = []   # last 5 (source, translation)
        self.pending_text: str = ""
        # Language weights carried by pending_text, so a [SKIP]ped fragment
        # still counts toward the source language of whatever it lands in.
        self.pending_weights: dict[str, int] = {}
        # Dominant language of pending_text. Only consulted in slot mode, to
        # notice when the held fragment is about to merge into speech in a
        # different language — see _flush_pending.
        self.pending_lang: Optional[str] = None
        # One phrase pulled off the inbox but held back because it starts a new
        # spoken language — see _run. Only ever touched by the worker thread.
        self._held: Optional[tuple[str, str]] = None
        # Coalescing across a language change produces one output covering two
        # spoken languages, which the two-slot caption mode cannot route (it
        # drops a line whose target equals the spoken language). Splitting
        # costs an extra round trip at every switch inside a backlog, so it is
        # only worth paying when a viewer could actually be in slot mode —
        # see slot_mode_available(), which _build_workers evaluates once.
        self.split_on_lang_change = split_on_lang_change
        self._run_thread: Optional[threading.Thread] = None

    def warm(self) -> None:
        self.backend.warmup()

    def start(self) -> None:
        self._run_thread = threading.Thread(target=self._run, daemon=True)
        self._run_thread.start()
        self.backend.start_keepalive(self.stop_event)

    def enqueue(self, source_lang: str, source_text: str) -> None:
        self.inbox.put((source_lang, source_text))

    def _next_item(self, block: bool) -> tuple[str, str]:
        """Next (spoken lang, phrase), held-back item first. Raises queue.Empty."""
        if self._held is not None:
            item, self._held = self._held, None
            return item
        if block:
            return self.inbox.get(timeout=0.25)
        return self.inbox.get_nowait()

    def _flush_pending(self) -> None:
        """Translate the held fragment alone, before it can merge across a
        language boundary.

        pending_text is filled by two paths — a [SKIP] and a failed API call —
        and both are bets that the *next* phrase will complete the fragment.
        That bet is off once the speaker changes language: merging then yields
        one output line covering two spoken languages, and slot routing has
        only N-1 boxes for N languages' worth of content, so one target's line
        is dropped and its readers lose the fragment entirely.

        `force` tells the backend not to answer [SKIP] — re-asking without it
        would almost certainly skip again, since the input and the rolling
        context are unchanged from the call that skipped in the first place.
        If it skips anyway, or the call fails, pending is left untouched and
        the caller falls through to the ordinary merge.
        """
        text, lang = self.pending_text, self.pending_lang
        try:
            out = self.backend.translate(self.context, text, force=True)
        except Exception as e:
            print(f"[{self.backend.target} flush error: {e}]", file=sys.stderr)
            self.backend.mark_activity()
            return
        if not out:
            # No caption for this fragment (e.g. a declined request, which the
            # backend has already logged). Drop it rather than merge it into
            # the next phrase, where it would most likely be declined again.
            self.pending_text = ""
            self.pending_weights = {}
            self.pending_lang = None
            return
        if "[SKIP]" in out:
            # Refused the directive. Harmless — the caller falls back to the
            # ordinary merge — but it cost a round trip and the merged line
            # will lose one target's caption, so it is worth seeing in the log
            # if it turns out to be common.
            print(f"[{self.backend.target} forced flush still skipped]",
                  file=sys.stderr)
            return
        self.pending_text = ""
        self.pending_weights = {}
        self.pending_lang = None
        self.context.append((text, out))
        if len(self.context) > 5:
            self.context.pop(0)
        prefixed = f"[{self.backend.target}] {out}"
        print(f"[Translation:{self.backend.target} flush] {prefixed}")
        self.on_translation(self.backend.target, prefixed, lang)

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                first = self._next_item(block=True)
            except queue.Empty:
                continue
            # Drain the whole backlog into one call. Phrases arrive about as
            # fast as a single translation round-trip, so translating strictly
            # one-per-call lets the queue (and the on-screen delay) grow
            # without bound; coalescing keeps the delay at worst one in-flight
            # call plus this one. When the worker is keeping up the queue is
            # empty and this is a batch of one, identical to prior behavior.
            batch = [first]
            while True:
                try:
                    nxt = self._next_item(block=False)
                except queue.Empty:
                    break
                if self.split_on_lang_change and nxt[0] != batch[-1][0]:
                    self._held = nxt  # starts a new spoken language — next call
                    break
                batch.append(nxt)
            # Slot mode only: a pending fragment about to merge into another
            # language gets translated on its own first. Outside slot mode
            # nothing reads the src label, so the merge is harmless and this
            # never fires — the [SKIP] and coalescing paths behave exactly as
            # they did before. `batch` is single-language whenever splitting
            # is on, so batch[-1][0] is the whole batch's language.
            if (self.split_on_lang_change and self.pending_text
                    and self.pending_lang != batch[-1][0]):
                self._flush_pending()
            weights = dict(self.pending_weights)
            parts = []
            for lang, text in batch:
                clean = _LANG_TAG_RE.sub("", text).strip()
                if not clean:
                    continue
                parts.append(clean)
                weights[lang] = weights.get(lang, 0) + _lang_weight(clean)
            clean_src = " ".join(parts)
            if not clean_src:
                continue
            src_lang = dominant_lang(weights, batch[-1][0])
            combined = (self.pending_text + " " + clean_src).strip() if self.pending_text else clean_src
            try:
                out = self.backend.translate(self.context, combined)
            except Exception as e:
                print(f"[{self.backend.target} translation error: {e}]", file=sys.stderr)
                self.backend.mark_activity()
                # Keep the batch for the next call — dropping it would lose a
                # whole backlog of speech on a transient API error.
                self.pending_text = combined
                self.pending_weights = weights
                self.pending_lang = src_lang
                continue
            if len(batch) > 1:
                print(f"[worker {self.backend.target}: coalesced={len(batch)}]",
                      file=sys.stderr)
            if not out:
                # No caption for this batch (e.g. a declined request, which the
                # backend has already logged). Drop it: an empty line on screen
                # helps nobody, and holding it for the next phrase would most
                # likely get that one declined too.
                self.pending_text = ""
                self.pending_weights = {}
                self.pending_lang = None
                continue
            if "[SKIP]" in out:
                self.pending_text = combined
                self.pending_weights = weights
                self.pending_lang = src_lang
                continue
            self.pending_text = ""
            self.pending_weights = {}
            self.pending_lang = None
            self.context.append((combined, out))
            if len(self.context) > 5:
                self.context.pop(0)
            prefixed = f"[{self.backend.target}] {out}"
            print(f"[Translation:{self.backend.target}] {prefixed}")
            self.on_translation(self.backend.target, prefixed, src_lang)


# ── Orchestration ─────────────────────────────────────────────────────────────


def slot_mode_available(source: str, targets: list[str]) -> bool:
    """True when every language the source can speak is also a target.

    That is exactly what the two-slot viewer needs: a phrase in a language
    nobody translates into has no line to route, so a box would blank out or
    swap languages mid-service. Nothing else can use the `src` label, so when
    this is False the batcher is free to coalesce across a language change.

    SOURCE_LANGS is the single source of truth here; control.html carries its
    own copy as SPOKEN_LANGS to gate the slot links, and the two must agree.
    """
    return set(SOURCE_LANGS.get(source, ())) == set(targets)


def _build_workers(client, source: str, targets: list[str],
                   outline: Optional[str], stop_event: threading.Event,
                   model: str, backend_cls) -> list[TranslationWorker]:
    """Construct one TranslationWorker per target. Per-worker cache eligibility
    is decided independently inside backend_cls.from_outline."""
    workers: list[TranslationWorker] = []
    split = slot_mode_available(source, targets)
    for t in targets:
        backend = backend_cls.from_outline(client, source, t, outline, model,
                                           forceable=split)
        w = TranslationWorker(
            backend=backend,
            source=source,
            stop_event=stop_event,
            split_on_lang_change=split,
            on_translation=lambda tgt, txt, src: _push_to_web(
                "translation", txt, fallback_lang=tgt, src=src
            ),
        )
        workers.append(w)
    return workers


def _record_cache_status(workers: list["TranslationWorker"]) -> None:
    """Publish each worker's post-warmup cache outcome for GET /api/config.

    `cached` comes from the API's own usage numbers, the only reliable signal:
    a prefix below the model's minimum cacheable length is ignored silently,
    with no error and no way to predict it from a fixed threshold (the minimum
    is per-model and not monotonic across generations). It needs both counters
    — a hit writes nothing and reads everything, so `written` alone would
    report a live cache as a failed one.
    """
    global _cache_status
    _cache_status = [
        {
            "target": w.backend.target,
            # getattr: these are Claude-backend fields, not part of the
            # documented Backend contract, and a missing one must not take
            # down session startup before the transcriber has even opened.
            "requested": getattr(w.backend, "cache_requested", False),
            "written": getattr(w.backend, "cache_written", 0),
            "read": getattr(w.backend, "cache_read", 0),
            "cached": bool(getattr(w.backend, "cache_written", 0)
                           or getattr(w.backend, "cache_read", 0)),
        }
        for w in workers
    ]


def run_session(api_key: str, device_index: int, anthropic_api_key: str,
                source: str, targets: list[str], outline: Optional[str],
                transcriber_cls, backend_cls, make_client_fn, model: str,
                transcripts_dir: str = TRANSCRIPTS_DIR) -> None:
    client = make_client_fn(anthropic_api_key)
    stop_event = threading.Event()

    workers = _build_workers(client, source, targets, outline, stop_event,
                             model, backend_cls)

    # Warm each cached worker's ephemeral cache before opening the mic.
    for w in workers:
        w.warm()
    _record_cache_status(workers)
    for w in workers:
        w.start()

    transcription_fallback = PRIMARY_SRC[source]

    def on_phrase(text: str) -> None:
        _push_to_web("transcription", text, fallback_lang=transcription_fallback)
        # The phrase's dominant language, computed once and shared by every
        # worker. Deliberately not the same as the transcription line's own
        # `lang` above, which is the *leading* [xx] tag: that one labels where
        # the phrase started, this one labels what it was mostly spoken in,
        # which is what the two-slot caption mode routes on.
        spoken = dominant_lang(
            phrase_lang_weights(text, transcription_fallback),
            transcription_fallback,
        )
        # Fan-out: enqueue the raw source phrase to every target worker.
        # Each worker applies its own [SKIP] logic and rolling context.
        for w in workers:
            w.enqueue(spoken, text)

    # Source-language speech only, as SRT, in <transcripts_dir>/<session start>.srt.
    transcript = SrtTranscript(transcripts_dir)
    print(f"Transcript: {transcript.path}")

    transcriber = transcriber_cls(source=source, api_key=api_key)
    try:
        transcriber.run(device_index, on_phrase, stop_event,
                        on_tokens=transcript.add_tokens)
    except KeyboardInterrupt:
        print("\nInterrupted by user.")
    except Exception as e:
        print(f"Error: {e}")
    finally:
        stop_event.set()
        transcript.close()


def _parse_and_validate_targets(source: str, target_arg: Optional[str]) -> list[str]:
    """Resolve --target against --source. Returns the validated target list in
    the order specified by the user (first target becomes the web default).

    A target may equal a source language when that source is bilingual (ko+en or
    es+en): matching segments pass through untranslated, exactly as --source
    multi already handles ko/en/es. --source en is pure English, so it can never
    target en (English → English does nothing)."""
    ALL = {"ko", "en", "es"}
    DEFAULTS = {"ko": "en", "multi": "ko,en,es"}

    if target_arg is None:
        if source not in DEFAULTS:
            sys.exit(f"--target is required for --source {source}")
        target_arg = DEFAULTS[source]

    targets = [t.strip() for t in target_arg.split(",") if t.strip()]
    tset = set(targets)

    if source == "multi":
        if tset != ALL or len(targets) != 3:
            sys.exit("--source multi requires --target ko,en,es (all three)")
        return targets

    if not targets or not tset.issubset(ALL):
        sys.exit(f"--target must be a non-empty subset of {sorted(ALL)}")
    if source == "en" and "en" in tset:
        sys.exit("--source en cannot target en (English → English does nothing); "
                 "choose ko and/or es")
    return targets


def main():
    parser = argparse.ArgumentParser(
        description="Soniox real-time sermon translation from microphone"
    )
    parser.add_argument(
        "--source", choices=["ko", "en", "es", "multi"], default="ko",
        help="Source language: ko (Korean + English), en (English only), "
             "es (Spanish + English), multi (Korean + English + Spanish). Default: ko.",
    )
    parser.add_argument(
        "--target", type=str, default=None,
        help="Comma-separated translation targets (e.g. 'en' or 'ko,es'). "
             "Defaults to 'en' when --source ko, and 'ko,en,es' when --source multi. "
             "Required for --source en or --source es.",
    )
    parser.add_argument("--device", type=int, default=None,
                        help="Audio input device index (skip interactive selection)")
    parser.add_argument("--port", type=int, default=8080,
                        help="Web caption server port (default: 8080, 0 to disable)")
    parser.add_argument("--tunnel", type=str, default="church-live",
                        help="Cloudflare tunnel name (default: church-live). "
                             "Use church-testing to exercise the mirrored test "
                             "stack without touching live. Use --no-tunnel to skip.")
    parser.add_argument("--no-tunnel", action="store_true",
                        help="Skip starting the Cloudflare tunnel.")
    parser.add_argument("--outline", type=str, default=None,
                        help="Path to a UTF-8 .txt sermon outline for context. "
                             "Enables per-target prompt caching when the combined "
                             "system prompt is long enough for the model to "
                             "cache it.")
    parser.add_argument("--transcripts-dir", type=str, default=TRANSCRIPTS_DIR,
                        help="Folder to save the session's SRT transcript in "
                             "(default: transcripts/ next to main.py).")
    parser.add_argument("--transcriber", choices=["soniox"], default="soniox",
                        help="Transcription backend (default: soniox). "
                             "Loads transcribe_<name>.py at startup.")
    parser.add_argument("--translator", choices=["claude"], default="claude",
                        help="Translation backend (default: claude). "
                             "Loads translate_<name>.py at startup.")
    args = parser.parse_args()

    try:
        tx_mod = importlib.import_module(f"transcribe_{args.transcriber}")
        tl_mod = importlib.import_module(f"translate_{args.translator}")
    except ModuleNotFoundError as e:
        sys.exit(f"Backend module not found: {e.name}")

    targets = _parse_and_validate_targets(args.source, args.target)

    outline_text: Optional[str] = None
    if args.outline is not None:
        outline_text = load_outline(args.outline)
        print(f"Loaded outline: {args.outline} ({len(outline_text)} chars)")

    global _default_target_lang, _current_source, _current_targets
    _default_target_lang = targets[0]
    _current_source = args.source
    _current_targets = targets

    load_dotenv(override=True)
    api_key = os.environ.get("SONIOX_API_KEY")
    if api_key is None:
        raise RuntimeError("Missing SONIOX_API_KEY. Set it in .env or environment.")

    anthropic_api_key = os.environ.get("ANTHROPIC_API_KEY")
    if anthropic_api_key is None:
        raise RuntimeError("Missing ANTHROPIC_API_KEY. Set it in .env or environment.")

    # Optional model override from the environment (e.g. CLAUDE_MODEL in .env, loaded
    # above). Falls back to the translation backend's DEFAULT_MODEL. Read here, after
    # load_dotenv, so a value set only in .env is honored.
    model = os.environ.get("CLAUDE_MODEL") or tl_mod.DEFAULT_MODEL
    # A backend may restrict which models it runs (translate_claude.py does).
    # Check now, before the mic opens, so a stale CLAUDE_MODEL in .env fails
    # with a clear message instead of a 400 at warmup.
    supported = getattr(tl_mod, "SUPPORTED_MODELS", None)
    if supported and model not in supported:
        raise RuntimeError(
            f"Translation model {model!r} is not supported by the "
            f"{args.translator} backend. Set CLAUDE_MODEL in .env to one of: "
            f"{', '.join(supported)} (or remove it to use {tl_mod.DEFAULT_MODEL}).")

    if args.device is not None:
        device_index = args.device
        dev = sd.query_devices(device_index)
        print(f"Using device [{device_index}]: {dev['name']}")
    else:
        device_index = None
        print("Using system default audio input device.")

    if args.port > 0:
        start_caption_server(args.port)
        print(f"Web captions: http://localhost:{args.port}")

    # The launcher starts control_server.py backgrounded (`… &`), which sets this
    # process tree's SIGINT disposition to SIG_IGN; main.py inherits it through
    # Popen. Without re-installing handlers, control_server's SIGINT-based stop is
    # silently ignored — it then falls back to SIGTERM, whose default action kills
    # this process WITHOUT running the finally below, orphaning the cloudflared
    # tunnel (which keeps competing for the shared named tunnel and breaks routing
    # for other devices). Re-installing a handler for both signals overrides the
    # inherited SIG_IGN and routes either signal through the finally so the tunnel
    # is always torn down. Installed before the tunnel starts so no signal can
    # arrive with a tunnel up but no handler yet.
    def _graceful_shutdown(signum, frame):
        # One-shot: ignore further signals once teardown has begun. A second
        # signal (e.g. control_server's SIGTERM fallback after its 5s SIGINT
        # timeout) would otherwise raise inside the finally below and abort it
        # before the tunnel is terminated.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _graceful_shutdown)
    signal.signal(signal.SIGTERM, _graceful_shutdown)

    tunnel_proc = None
    if args.tunnel and not args.no_tunnel:
        try:
            tunnel_proc = start_cloudflare_tunnel(args.tunnel, args.port)
            public_url = tunnel_public_url(args.tunnel)
            suffix = f" → {public_url}" if public_url else ""
            print(f"Cloudflare tunnel '{args.tunnel}' started{suffix}")
        except (RuntimeError, OSError) as e:
            print(f"Warning: could not start Cloudflare tunnel: {e}\n"
                  f"Continuing with local captions only at http://localhost:{args.port}.",
                  file=sys.stderr)

    try:
        print(f"Translation mode: {args.source} → {', '.join(targets)}")
        run_session(api_key, device_index, anthropic_api_key,
                    source=args.source, targets=targets, outline=outline_text,
                    transcriber_cls=tx_mod.Transcriber, backend_cls=tl_mod.Backend,
                    make_client_fn=tl_mod.make_client, model=model,
                    transcripts_dir=args.transcripts_dir)
    finally:
        if tunnel_proc:
            tunnel_proc.terminate()
            # 3s keeps a normal stop inside control_server's 5s SIGINT window;
            # kill() covers a cloudflared that ignores SIGTERM (the launcher's
            # pkill backstop is also SIGTERM, so it couldn't reap that either).
            try:
                tunnel_proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                tunnel_proc.kill()


if __name__ == "__main__":
    main()
