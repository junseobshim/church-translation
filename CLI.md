# CLI Reference

Direct command-line usage for `main.py`. The recommended way to run the system is via the control panel (see README); these commands are for developer use.

## Running

```bash
# Korean (mixed with English) → English  (default)
python main.py

# English → Korean
python main.py --source en --target ko

# Korean → English AND Spanish (parallel translation streams on separate URLs)
python main.py --source ko --target en,es

# Spanish (mixed with English) → English
python main.py --source es --target en

# Multilingual (ko + en + es speech) → all three translation streams
python main.py --source multi
```

You'll be prompted to select an audio input device, then transcription and translation begin immediately. A web caption server starts on port 8080 by default.

`--source` picks Soniox's strict language hints: `ko` → `[ko, en]`, `en` → `[en]`, `es` → `[es, en]`, `multi` → `[ko, en, es]`. `--target` accepts a comma-separated subset of `{ko, en, es}`; `--source multi` is fixed at `--target ko,en,es`. `--target` is required for `--source en` and `--source es`; defaults exist only for `ko` (→ `en`) and `multi` (→ `ko,en,es`). Bilingual sources (`ko`, `es`) may include their own base language as a same-language passthrough target (e.g. `--source ko --target ko,en`) — matching segments pass through untranslated. Only `--source en` cannot target `en`.

### Sermon Outline (optional)

If you have the sermon outline ahead of time, pass it with `--outline` to give Claude topical and structural context. This also activates Anthropic prompt caching, making every subsequent translation call cheaper and slightly faster.

```bash
python main.py --outline path/to/sermon.txt
```

- On the command line, `--outline` takes a **UTF-8 plain-text** file. (The control panel additionally accepts a Word `.docx` upload, which it converts to text in the browser before sending — so `.docx` works from the panel, not from the `--outline` flag.) Any `.txt` with bullet points, verse references, or prose works. For a multilingual sermon, use a single multilingual outline; it is attached verbatim to every target worker's system prompt.
- Caching is requested whenever an outline is supplied. Whether it takes effect depends on the model's minimum cacheable prefix, which varies by model (512–4096 tokens) and is not predictable from a fixed threshold — so the script measures the API's own usage numbers after warmup instead. If nothing was cached it warns on stderr, skips the keepalive, and the control panel shows the same warning.
- With multiple `--target` languages, each target worker caches its own system-prompt + outline independently and has its own keep-alive ping. Expect one `Cache warmed` message per cached worker at startup.
- The cache has a 5-minute lifetime between calls. A keep-alive ping fires every 4m30s of silence so the cache survives long pauses.
- The outline is used as **context only** — Claude is instructed to translate what is actually said, even when the speaker rhetorically diverges from the outline.



## Uploading the sermon transcript

After a Sunday service, on the live computer (the **Upload sermon transcript** button in the native app and in the control panel does the same):

```bash
python sermon_upload.py              # most recent Sunday, today included
python sermon_upload.py --dry-run    # write the file, don't upload
```

It reads every transcript saved that Sunday in `transcripts/` and in the native app's folder, `~/Library/Application Support/Church Translation/Transcripts/` (one per session, merged onto one timeline), asks Claude (`claude-sonnet-5-5`) where the sermon starts and ends, and stops if it can't find both. The selection runs from the preacher's first words at the pulpit (thanks for the choir included; a scripture reading before the choir's song left out) to the "Amen" of the closing prayer, plus a one-line handoff right after it. It writes that stretch as `transcripts/<date>-<congregation>.srt`, timed from the preacher's first words, and uploads it with `curl` to `SERMON_UPLOAD_URL` from `.env`. HTTP 201 means stored; 403 means the link is wrong or no longer valid. Running it again replaces the uploaded file. After a successful upload it deletes transcripts in both folders dated before the previous Sunday, so session and sermon files from the last two Sundays (and anything in between) are kept; a dry run only lists what it would delete.

The congregation comes from the macOS account it runs under: `kc`, `ec` or `harvest` (Korean, English, Harvest Spanish) when the username is one of those (ignoring case), otherwise `kc`. It names the file and tells Claude the service language.

`--date YYYY-MM-DD` picks another service day and `--dir PATH` uses only that transcripts folder, for the sermon file too. The native app passes its own folder this way and takes the upload link from Settings → API Keys, so it doesn't see transcripts in the repo's `transcripts/`. `--json` prints the result as JSON for the app.

## CLI Options


| Flag                        | Default                                                                       | Description                                                                                                                                                                                                 |
| --------------------------- | ----------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--source {ko,en,es,multi}` | `ko`                                                                          | Source language. `ko` = Korean + English, `en` = English only, `es` = Spanish + English, `multi` = Korean + English + Spanish. Sets Soniox's strict language hints.                                         |
| `--target CSV`              | `en` when `--source ko`, `ko,en,es` when `--source multi`; required otherwise | Comma-separated translation targets. Must be a non-empty subset of `{ko,en,es}`. Bilingual sources (`ko`, `es`) may include their own base language as a passthrough target; `--source en` cannot target `en`. For `--source multi`, must be exactly `ko,en,es`. Each target runs as its own parallel Claude worker. |
| `--device N`                | (interactive)                                                                 | Audio input device index (skip selection prompt)                                                                                                                                                            |
| `--port PORT`               | `8080`                                                                        | Web caption server port (`0` to disable)                                                                                                                                                                    |
| `--tunnel NAME`             | `church-live`                                                                 | Cloudflare tunnel name to start                                                                                                                                                                             |
| `--no-tunnel`               | —                                                                             | Skip starting the Cloudflare tunnel                                                                                                                                                                         |
| `--outline PATH`            | —                                                                             | Path to a UTF-8 `.txt` sermon outline. Requests per-target prompt caching; whether it takes effect is measured after warmup and reported.                                                                               |
| `--transcriber {soniox}`    | `soniox`                                                                      | Transcription backend. Loads `transcribe_<name>.py` at startup. More options will be added as alternative backends land (e.g. `mlx-whisper`, `azure`).                                                      |
| `--translator {claude}`     | `claude`                                                                      | Translation backend. Loads `translate_<name>.py` at startup. More options will be added as alternative backends land (e.g. `qwen-mlx`, `gemini`).                                                           |

**Environment variable:** Set `CLAUDE_MODEL` in `.env` to choose the translation model. Supported: `claude-sonnet-5-5` (the default) and `claude-haiku-5-5` (`SUPPORTED_MODELS` in `translate_claude.py`). Any other value stops the session at startup with an error. Applies at startup; takes precedence over the backend's `DEFAULT_MODEL`.

**Thinking and effort:** thinking is turned off, so a caption never waits on a thinking pause. The two models spell this differently (`THINKING_OFF` in `translate_claude.py`): Sonnet 5.5 takes `{"type": "between_tools"}` and rejects `disabled`, and Haiku 5.5 takes `{"type": "disabled"}` and rejects `between_tools`. Leaving `thinking` unset would mean adaptive thinking on both. Every request pins `output_config.effort: "low"` (`EFFORT`); both thinking-off settings require `high` or below. The API defaults are `high` (Sonnet 5.5) and `medium` (Haiku 5.5), hence the explicit setting. The same settings go on all three call shapes (cache warmup, translation, keepalive), because thinking and effort are part of the cached prompt and a mismatch would write a separate cache entry. Warmup and keepalive send `max_tokens: 0`, which writes or refreshes the cache without generating any output.
