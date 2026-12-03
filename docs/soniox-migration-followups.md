# Soniox SDK migration: rollout and follow-ups

The move to the `soniox` SDK, `stt-rt-v6` and stream reconnect was finished
and tested on 2026-12-03. This file keeps only what's left.

## Upgrade each live account (kc, ec, harvest)

Do this before **2026-12-15**, when Soniox removes `stt-rt-v5` (old code gets
moved to v6 regardless). The old code stops working on **2027-01-15**, when
Soniox stops accepting the API key in the start message.

1. Pull the changes.
2. Run `venv/bin/pip install -r requirements.txt`. Without it, the new code
   fails at import (`soniox` is a new dependency).
3. Quit and reopen the control panel, since `control_server.py` changed.

No Automator app rebuild is needed: `launcher.sh` is unchanged. Don't add a
runtime dependency check (decided against earlier).

An existing venv keeps its Python version; only the packages change. A fresh
install (`SETUP.md`) currently gets Python 3.15 with `anthropic` 0.125 and
`websockets` 17.4, which was tested end to end on 2026-12-03.

## Later: test reverse term hints

For an English source with a Korean target, the prompt maps
Pastor Joe → 정목사 and Remnant Church → 그루터기 교회. These were never
exercised, because the ec test clip (`bOy-MVNejng` from 3:30) doesn't mention
either. Run an ec recording where they're spoken through `--source en
--target ko` and check the Korean captions use 정목사 and 그루터기 교회.

## Later: outline quality test

Outline *caching* is tested: outlines from one line to ~12k tokens all cache on
Sonnet 5.5, and every call reads the cache. Outline *quality* isn't.

- Use a real sermon recording with its real outline (`--outline`).
- Check that captions translate what's said rather than following the
  outline, especially where the preacher departs from it.
- The outline wrapper (`OUTLINE_WRAPPER` in `main.py`) still uses the old
  capitalised wording ("Do NOT use it to…"). Consider rewriting it in the
  plain style of the current prompt, then re-test.

## How the 2026-12 tests were run

Stream a recording through the production `main.py` at real-time pace, with
only `iter_audio_chunks` patched to read the file in 100 ms chunks. Make the
file with `ffmpeg -ss <start> -t 600 -i in.webm -ac 1 -ar 16000 -f s16le
out.pcm`. Real-time pace matters, because phrase cutting depends on timing.
Run at most 10 at once: that's Soniox's concurrent-stream limit per
organization (an 11th gets `429 limit_exceeded` and keeps retrying).
