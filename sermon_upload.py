"""Cut the sermon out of a Sunday's transcripts and upload it.

Run by the operator after the service, on the live computer — from the native
app's or the control panel's "Upload sermon transcript" button, or with:

    python sermon_upload.py              # most recent Sunday (today if Sunday)
    python sermon_upload.py --dry-run    # write the file, don't upload

Steps:
  1. Read every transcript main.py saved on that Sunday, from the repo's
     transcripts/ and the native app's transcripts folder. There is one SRT per
     session, so a stop/restart during the service leaves several files; they
     are merged onto one wall-clock timeline using the start time in each
     file's name.
  2. Ask Claude where the sermon starts and ends across all of them. Stop if
     it can't point to both clearly.
  3. Write that stretch as transcripts/<date>-<congregation>.srt (kc, ec or
     harvest, from the macOS account it runs under; the native app passes
     --dir, so there it goes in the app's transcripts folder), timed from the
     preacher's first words. Gaps (silence, a restart) keep their real length,
     so the file still lines up with a recording after one constant shift.
  4. Upload it with curl to the link in SERMON_UPLOAD_URL (.env, or
     the native app's Settings). 201 = stored,
     403 = the link is wrong or no longer valid. Uploading again under the
     same name replaces the earlier file.
  5. After a successful upload, delete transcripts (session and sermon files)
     dated before the previous Sunday, so each folder keeps two Sundays.
"""

import argparse
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Optional, Sequence

import anthropic
from dotenv import load_dotenv
from pydantic import BaseModel

from transcript import APP_TRANSCRIPTS_DIR, TRANSCRIPTS_DIR, _srt_time

# The live computer has one macOS account per congregation, named like the
# file suffix. Any other account (a developer's machine) counts as kc.
CONGREGATION_LANGUAGE = {"kc": "Korean", "ec": "English", "harvest": "Spanish"}
DEFAULT_CONGREGATION = "kc"
MODEL = "claude-sonnet-5-5"
UPLOAD_URL_ENV = "SERMON_UPLOAD_URL"
# Where the operator fixes a missing or bad key/link, for error messages.
SETTINGS_HINT = "the app's Settings → API Keys (or .env)"

# Control panel / command-line sessions save in the first, the native app in the
# second. The cut sermon is written to the first.
DEFAULT_DIRS = (Path(TRANSCRIPTS_DIR), Path(APP_TRANSCRIPTS_DIR))

KEEP_SUNDAYS = 2  # this Sunday and the one before

_SESSION_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})\.srt$")
# Every file this pipeline writes: session transcripts and cut sermons.
_DATED_TRANSCRIPT = re.compile(
    r"^(\d{4}-\d{2}-\d{2})(?:_\d{2}-\d{2}-\d{2}|-(?:%s))\.srt$" % "|".join(CONGREGATION_LANGUAGE))


def _check_sdk() -> None:
    """messages.parse (structured output) needs anthropic 0.96+; an older
    install would otherwise fail with an AttributeError deep in find_sermon."""
    try:
        have = tuple(int(x) for x in anthropic.__version__.split(".")[:2])
    except ValueError:
        return
    if have < (0, 96):
        raise SermonUploadError(
            f"The installed anthropic package ({anthropic.__version__}) is too old "
            f"for sermon upload; it needs 0.96 or newer. In the church-translation "
            f"folder, run: venv/bin/pip install -r requirements.txt")


def current_congregation() -> str:
    """kc, ec or harvest when the macOS account has that name (any case), else kc."""
    user = getpass.getuser().lower()
    return user if user in CONGREGATION_LANGUAGE else DEFAULT_CONGREGATION
_TIMING = re.compile(r"(\d+):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d+):(\d{2}):(\d{2})[,.](\d{3})")


class SermonUploadError(Exception):
    """A stop the operator should see, worded for them."""


@dataclass
class Cue:
    start_ms: float  # epoch ms, so cues from different sessions share one timeline
    end_ms: float
    text: str
    session: int  # index of the transcript file it came from


# ── Reading the day's transcripts ─────────────────────────────────────────────

def most_recent_sunday(today: Optional[date] = None) -> date:
    today = today or date.today()
    return today - timedelta(days=(today.weekday() + 1) % 7)  # Mon=0 … Sun=6


def _parse_srt(path: Path) -> list[tuple[int, int, str]]:
    cues = []
    for block in re.split(r"\n\s*\n", path.read_text(encoding="utf-8").replace("\r\n", "\n")):
        lines = block.strip().split("\n")
        for i, line in enumerate(lines[:2]):
            m = _TIMING.search(line)
            if m:
                g = [int(x) for x in m.groups()]
                start = ((g[0] * 60 + g[1]) * 60 + g[2]) * 1000 + g[3]
                end = ((g[4] * 60 + g[5]) * 60 + g[6]) * 1000 + g[7]
                text = " ".join(l.strip() for l in lines[i + 1:] if l.strip())
                if text:
                    cues.append((start, end, text))
                break
    return cues


def load_day(directories: Sequence[Path], day: date) -> tuple[list[Cue], list[datetime]]:
    """All cues from `day`'s session files, in time order, plus each session's
    start time. Cue times in a file are offsets from the session start named
    in the file (to the second, so files line up within ~1s of each other)."""
    files = []
    for directory in directories:
        for path in directory.glob(f"{day.isoformat()}_*.srt"):
            m = _SESSION_FILE.match(path.name)
            if m:
                files.append((datetime.strptime(f"{m[1]} {m[2]}", "%Y-%m-%d %H-%M-%S"), path))
    if not files:
        raise SermonUploadError(f"No transcripts from Sunday {day} in "
                                f"{' or '.join(map(str, directories))}.")
    files.sort()

    cues: list[Cue] = []
    for n, (started, path) in enumerate(files):
        t0 = started.timestamp() * 1000
        cues += [Cue(t0 + s, t0 + e, text, n) for s, e, text in _parse_srt(path)]
    if not cues:
        raise SermonUploadError(f"The transcripts from Sunday {day} are empty.")
    cues.sort(key=lambda c: c.start_ms)
    return cues, [started for started, _ in files]


def _clock(epoch_ms: float) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000).strftime("%H:%M:%S")


# ── Finding the sermon ────────────────────────────────────────────────────────

SYSTEM_PROMPT = """\
You are given the raw speech-to-text captions from one Sunday at a church, and you \
find where the sermon portion starts and ends. The user message says which \
language the service is in; other languages may be mixed in.

The captions are numbered and carry the local clock time. Recording was stopped \
and restarted at times; each restart is marked. Expect things that are not the \
service (sound checks, chatter before it starts), and expect sung lyrics to be \
badly transcribed.

Select the whole time the preacher is at the pulpit for the sermon:
- Start at the preacher's first words on taking the pulpit for the sermon. That \
is often thanks for the choir's or praise team's song just before, a greeting, or \
a brief remark or announcement before the sermon title. Leave out the scripture \
reading when it is separated from the preacher's first words by a song.
- End at the "Amen" (아멘, Amén) that closes the preacher's prayer at the end of \
the sermon, with one addition: when the caption right after that Amen is a short line handing \
off to the next part of the service (asking everyone to stand and sing, \
announcing communion or the offering), it belongs to the selection, so end on \
that caption. Never go further into the next part itself.
- A restart in the middle of the sermon is fine; the selection can span it.

Set found to false, and leave both caption numbers null, when there is no \
sermon, when the recording begins after the sermon had already started or stops \
before it ended, or when you cannot tell where it starts or ends.

In explanation, say in one or two sentences what the first and last selected \
captions are (or why nothing was selected)."""


class SermonBounds(BaseModel):
    explanation: str
    found: bool
    start_caption: Optional[int]
    end_caption: Optional[int]


def _captions_for_model(cues: list[Cue], sessions: list[datetime]) -> str:
    out, last_session = [], None
    for n, cue in enumerate(cues, 1):
        if cue.session != last_session:
            out.append(f"--- recording started at {sessions[cue.session]:%H:%M:%S} ---")
            last_session = cue.session
        out.append(f"{n} [{_clock(cue.start_ms)}] {cue.text}")
    return "\n".join(out)


def find_sermon(cues: list[Cue], sessions: list[datetime], api_key: str,
                day: date, language: str) -> tuple[int, int, str]:
    """Zero-based (first, last) cue indices of the sermon, plus Claude's note."""
    client = anthropic.Anthropic(api_key=api_key)
    try:
        response = client.messages.parse(
            model=MODEL,
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            output_config={"effort": "medium"},
            output_format=SermonBounds,
            messages=[{
                "role": "user",
                "content": f"Captions from Sunday {day}. The service is in "
                           f"{language}.\n\n"
                           + _captions_for_model(cues, sessions),
            }],
        )
    except anthropic.APIError as e:
        raise SermonUploadError(f"Couldn't reach Claude to find the sermon: {e}") from e

    if response.stop_reason == "refusal":
        raise SermonUploadError("Claude declined to read the transcript. Nothing was uploaded.")
    bounds = response.parsed_output
    if bounds is None:
        raise SermonUploadError(
            f"Claude's answer couldn't be read (stop reason: {response.stop_reason}).")

    if not bounds.found:
        raise SermonUploadError(f"No clear sermon start and end. {bounds.explanation}")
    first, last = bounds.start_caption, bounds.end_caption
    if first is None or last is None or not 1 <= first <= last <= len(cues):
        raise SermonUploadError(
            f"Claude returned an invalid caption range ({first}–{last}). Try again.")
    return first - 1, last - 1, bounds.explanation


# ── Writing and uploading ─────────────────────────────────────────────────────

def write_srt(cues: list[Cue], path: Path) -> None:
    """Cues as SRT, shifted so the first one starts at 00:00:00,000."""
    t0 = cues[0].start_ms
    blocks = [
        f"{n}\n{_srt_time(round(c.start_ms - t0))} --> {_srt_time(round(c.end_ms - t0))}\n{c.text}"
        for n, c in enumerate(cues, 1)
    ]
    path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")


def _blob_url(link: str, filename: str) -> str:
    """The upload link as given (…/inbox?…) with "/<filename>" inserted
    before the "?"."""
    base, _, token = link.partition("?")
    return f"{base}/{filename}?{token}"


def upload(path: Path, link: str) -> None:
    curl = shutil.which("curl") or "/usr/bin/curl"
    cmd = [curl, "-sS", "--max-time", "120", "-X", "PUT",
           "-H", "x-ms-blob-type: BlockBlob", "--data-binary", f"@{path}",
           "-w", "\n%{http_code}", _blob_url(link, path.name)]
    try:
        # cwd: the @file reference is resolved relative to it.
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=150,
                                cwd=path.parent)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SermonUploadError(f"Upload didn't run: {e}") from e

    body, _, code = result.stdout.rpartition("\n")
    if code == "201":
        return
    if code == "403":
        raise SermonUploadError(
            "Upload refused (403): the upload link is wrong or no longer valid. "
            f"Check the sermon upload link in {SETTINGS_HINT}, or ask for a new link.")
    detail = (body.strip() or result.stderr.strip())[:300]
    raise SermonUploadError(
        f"Upload failed (HTTP {code or 'none'}). {detail}".strip())


def prune_old(directories: Sequence[Path], day: date, dry_run: bool,
              log: Callable[[str], None]) -> list[str]:
    """Delete transcripts dated before the oldest of the KEEP_SUNDAYS Sundays
    ending at `day` (anything in between, like a midweek test, is kept).
    Only names this pipeline writes are touched. Returns the names removed
    (or, on a dry run, the names that would be)."""
    cutoff = day - timedelta(weeks=KEEP_SUNDAYS - 1)
    old = sorted(p for d in directories if d.is_dir() for p in d.iterdir()
                 if (m := _DATED_TRANSCRIPT.match(p.name))
                 and date.fromisoformat(m[1]) < cutoff)
    removed = []
    for p in old:
        try:
            if not dry_run:
                p.unlink()
            removed.append(p.name)
        except OSError as e:  # the upload already succeeded; don't fail over this
            log(f"[Sermon] Couldn't delete {p.name}: {e}")
    if removed:
        verb = "Would delete" if dry_run else "Deleted"
        log(f"[Sermon] {verb} {len(removed)} transcript(s) from before {cutoff}: "
            f"{', '.join(removed)}")
    return removed


# ── Entry point shared by the CLI and the control panel ──────────────────────

def run(directories: Sequence[Path] = DEFAULT_DIRS, day: Optional[date] = None,
        dry_run: bool = False, log: Callable[[str], None] = print) -> dict:
    """Do all the steps. Returns a summary for display; raises
    SermonUploadError with an operator-facing message on any stop."""
    _check_sdk()
    load_dotenv(Path(__file__).with_name(".env"), override=True)
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise SermonUploadError(f"Missing the Anthropic API key. Add it in {SETTINGS_HINT}.")
    link = os.environ.get(UPLOAD_URL_ENV, "").strip()
    if not link:
        if not dry_run:
            raise SermonUploadError(f"Missing the sermon upload link. Add it in {SETTINGS_HINT}.")
        log(f"[Sermon] Warning: {UPLOAD_URL_ENV} isn't set; a real run "
            f"would stop here.")

    day = day or most_recent_sunday()
    congregation = current_congregation()
    cues, sessions = load_day(directories, day)
    log(f"[Sermon] {len(cues)} captions from {len(sessions)} transcript(s) on {day} "
        f"({congregation}). Asking Claude where the sermon is…")

    first, last, explanation = find_sermon(cues, sessions, api_key, day,
                                           CONGREGATION_LANGUAGE[congregation])
    sermon = cues[first:last + 1]
    log(f"[Sermon] Captions {first + 1}–{last + 1}: {explanation}")

    notes = []
    for prev, cur in zip(sermon, sermon[1:]):
        if cur.session != prev.session:
            notes.append(f"Recording restarted during the sermon; nothing was captured "
                         f"from {_clock(prev.end_ms)} to {_clock(cur.start_ms)}.")
    for note in notes:
        log(f"[Sermon] Note: {note}")

    directories[0].mkdir(parents=True, exist_ok=True)
    path = directories[0] / f"{day.isoformat()}-{congregation}.srt"
    write_srt(sermon, path)
    duration = int((sermon[-1].end_ms - sermon[0].start_ms) / 1000)
    log(f"[Sermon] Wrote {path} ({len(sermon)} captions, "
        f"{_clock(sermon[0].start_ms)}–{_clock(sermon[-1].end_ms)}).")

    if not dry_run:
        log("[Sermon] Uploading…")
        upload(path, link)
        log(f"[Sermon] Uploaded {path.name} (201).")

    removed = prune_old(directories, day, dry_run, log)

    return {
        "file": path.name,
        "path": str(path),
        "uploaded": not dry_run,
        "captions": len(sermon),
        "start": _clock(sermon[0].start_ms),
        "end": _clock(sermon[-1].end_ms),
        "duration": f"{duration // 60}:{duration % 60:02d}",
        "first": sermon[0].text,
        "last": sermon[-1].text,
        "explanation": explanation,
        "notes": notes,
        "deleted": removed,
    }


def main():
    parser = argparse.ArgumentParser(
        description="Find the sermon in a Sunday's transcripts and upload it as "
                    "<date>-kc.srt.")
    parser.add_argument("--date", type=date.fromisoformat, default=None,
                        help="Service date (YYYY-MM-DD). Default: the most recent "
                             "Sunday, today included.")
    parser.add_argument("--dir", type=Path, default=None,
                        help="Use only this folder of session transcripts "
                             "(default: transcripts/ plus the native app's folder).")
    parser.add_argument("--dry-run", action="store_true",
                        help="Write the sermon file but don't upload it.")
    parser.add_argument("--json", action="store_true",
                        help="Print only the result to stdout, as JSON (an \"error\" "
                             "key on failure), and progress to stderr. Used by the "
                             "native app (SessionController.swift).")
    args = parser.parse_args()
    directories = [args.dir] if args.dir else DEFAULT_DIRS

    if args.json:
        def log(message: str) -> None:
            print(message, file=sys.stderr, flush=True)
        try:
            result = run(directories, args.date, args.dry_run, log)
        except SermonUploadError as e:
            log(f"[Sermon] Stopped: {e}")
            result = {"error": str(e)}
        except Exception as e:
            log(f"[Sermon] Unexpected error: {e!r}")
            result = {"error": f"Unexpected error: {e}"}
        print(json.dumps(result))
        sys.exit(1 if "error" in result else 0)

    try:
        summary = run(directories, args.date, args.dry_run)
    except SermonUploadError as e:
        sys.exit(f"[Sermon] Stopped: {e}")
    print(f"\nSermon {summary['start']}–{summary['end']} ({summary['duration']}), "
          f"{summary['captions']} captions")
    print(f"  first: {summary['first']}")
    print(f"  last:  {summary['last']}")
    print(f"  file:  {summary['path']}" + ("" if summary["uploaded"] else "  (not uploaded)"))
    if summary["deleted"]:
        print(f"  {'would delete' if args.dry_run else 'deleted'}: "
              f"{len(summary['deleted'])} old transcript(s)")


if __name__ == "__main__":
    main()
