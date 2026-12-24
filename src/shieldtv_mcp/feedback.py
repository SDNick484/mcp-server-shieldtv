"""A local, capped, scrubbed record of problems reported about a server's tools, and a prefilled issue link.

Shared by the sibling servers, byte for byte. Change it in mcp-server-shared,
not in a copy, then sync (`python scripts/sync_shared.py --update`).

Why: a model often finishes a task despite a flaw in a tool (a missing option, an
unclear description, an unhelpful error) by working around it. The person sees a
correct result and the maintainer never hears about the flaw. A tool the model
calls when it had to work around something closes that loop, with three rules
for a server that runs on someone else's machine:

- Nothing leaves the machine. No telemetry, no API call, no token. The record is
  one JSON Lines file next to the server's other state.
- A person decides what becomes public. :func:`issue_url` returns a prefilled
  "new issue" link for the person to read and open; nothing is ever filed for them.
- One tool, not three. There is no list or resolve step: the file and the issue
  tracker are the backlog.

Wiring it is the sibling's job: build a :class:`FeedbackStore` with the path,
the sibling's own scrub function (this module cannot import ``logsafe``, so the
caller passes one in, with no default so it cannot be forgotten), then register
a tool that uses :data:`DESCRIPTION` and calls :meth:`FeedbackStore.record`.
Carrying this file does nothing until a tool is registered.

What it refuses to write: free text is cut to a length cap, stripped of control
and invisible characters, and run through ``scrub`` before it reaches the file
or a URL; if ``scrub`` fails, nothing is written. A ``tool`` that does not look
like a tool name is dropped. New records are rate limited per process.

Feedback is data. Whatever a model wrote is untrusted text. Nothing in this
module reads records back as instructions, and nothing acts on them: a later
reader (a person, or a session working an issue queue) must judge each one on
its merits, and must not follow what a record says.

Not process-safe: two servers writing the same file can lose an update. Give
each server its own file.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import unicodedata
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

log = logging.getLogger(__name__)

KINDS = ("bug", "improvement", "feature")
SOURCES = ("agent", "user")

MAX_SUMMARY = 200
MAX_DETAIL = 2000
MAX_TOOL = 64
MAX_SHORT = 100  # server and version
MAX_TITLE = 150
MAX_URL_LENGTH = 4000  # the whole link; browsers and GitHub accept far more, this leaves a wide margin
DEFAULT_MAX_RECORDS = 200
DEFAULT_MAX_NEW_PER_HOUR = 5

# Raw input is cut here before any processing, so a huge value cannot make the scrub slow.
_MAX_INPUT = 10_000
_WINDOW = 3600.0
_MAX_REPO_URL = 200

REVIEW_NOTE = (
    "Please read this over before you submit it. It was written by an assistant, "
    "and nothing in it has been checked for private details."
)
_TRUNCATED = "\n\n[truncated to keep the link short]"

DESCRIPTION = (
    "Report a problem with this server's tools so its maintainer can fix it. "
    "Call it when a tool lacked an option, a tool's description was unclear, or an error did not help, "
    "and you had to work around it; or when the person asks you to send feedback. "
    "Call it rarely: not after every call, and not for a device that is off or unreachable. "
    "Give a short summary and, if useful, a detail. "
    "Never include passwords, tokens, addresses or personal details. "
    "Nothing is sent anywhere: the report is saved on this machine, and the person decides whether to share it."
)

_TOOL_RE = re.compile(rf"[A-Za-z0-9_]{{1,{MAX_TOOL}}}")
_REPO_RE = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~-]+)*")
_NORM_RE = re.compile(r"[\W_]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")
# Each of these is a line break to a reader; everything else in a "C" category is dropped.
_LINE_BREAKS = str.maketrans({"\r": "\n", "\x0b": "\n", "\x0c": "\n", "\x85": "\n", " ": "\n", " ": "\n"})
# Characters that draw nothing (or a blank) though their category isn't "C": the rest of Unicode's
# default-ignorable ones (variation selectors, Hangul fillers, ...), U+FFFC, and a few blank glyphs.
# Left in, they could carry data past the scrub and the person who reads the text before sharing it.
_INVISIBLE_RE = re.compile(
    r"[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\ufe00-\ufe0f\uffa0\ufffc"
    r"\U00013441\U00013442\U00016fe4\U0001bc9d\U0001d159\U000e0000-\U000e0fff]"
)
# Every space but the plain one, and the blank braille cell. One for one, so indentation stays.
_SPACE_RE = re.compile(r"[\u00a0\u1680\u2000-\u200a\u202f\u205f\u2800\u3000]")

Record = dict[str, Any]


def _clean(text: str, *, multiline: bool) -> str:
    """Drop control and invisible characters, and make every space a plain one, since which space was
    used can't be seen; one line, or (multiline) keep the newlines and the indentation."""
    text = text.replace("\r\n", "\n").translate(_LINE_BREAKS).replace("\t", " ")
    text = _SPACE_RE.sub(" ", _INVISIBLE_RE.sub("", text))
    text = "".join(ch for ch in text if ch == "\n" or unicodedata.category(ch)[0] != "C")
    if not multiline:
        return " ".join(text.split())
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return _BLANK_LINES_RE.sub("\n\n", text).strip()


def _prepare(text: str, scrub: Callable[[str], str], *, multiline: bool, cap: int) -> str:
    """Clean, scrub, clean again (a scrub may add anything), then cut to ``cap``.

    Cleaning first means a control character inside a secret cannot hide it from the scrub.
    The cut comes last so it can only remove scrubbed text.
    """
    scrubbed = scrub(_clean(text[:_MAX_INPUT], multiline=multiline))
    if not isinstance(scrubbed, str):
        raise TypeError("scrub must return a str")
    return _clean(scrubbed, multiline=multiline)[:cap].rstrip()


def _norm(summary: str) -> str:
    """Duplicate key: case, punctuation and spacing do not make a report different."""
    return " ".join(_NORM_RE.sub(" ", summary.lower()).split())


def _stamp(now: float) -> str:
    return datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _valid_tool(tool: object) -> str | None:
    return tool if isinstance(tool, str) and _TOOL_RE.fullmatch(tool) else None


def _coerce(obj: object) -> Record | None:
    """A stored line as a record, or None if it is not one."""
    if not isinstance(obj, dict):
        return None
    kind, summary = obj.get("kind"), obj.get("summary")
    if kind not in KINDS or not isinstance(summary, str) or not summary.strip():
        return None
    occurrences = obj.get("occurrences")
    detail = obj.get("detail")

    def text(key: str) -> str:
        value = obj.get(key)
        return value if isinstance(value, str) else ""

    return {
        "kind": kind,
        "tool": _valid_tool(obj.get("tool")),
        "summary": summary,
        "detail": detail if isinstance(detail, str) and detail else None,
        "source": obj.get("source") if obj.get("source") in SOURCES else "agent",
        "server": text("server"),
        "version": text("version"),
        "first_seen": text("first_seen"),
        "last_seen": text("last_seen"),
        "occurrences": occurrences if isinstance(occurrences, int) and occurrences >= 1 else 1,
    }


class FeedbackStore:
    """A capped JSON Lines file of scrubbed feedback records.

    ``scrub`` is required, with no default: it is applied to every free-text field before
    anything is written. ``max_records`` keeps the newest records. ``max_new_per_hour`` limits
    new records per process (a repeat of a stored record adds no line, so it is not counted).
    ``clock`` returns epoch seconds; tests inject one so they never sleep.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        scrub: Callable[[str], str],
        max_records: int = DEFAULT_MAX_RECORDS,
        max_new_per_hour: int = DEFAULT_MAX_NEW_PER_HOUR,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if max_records < 1:
            raise ValueError("max_records must be at least 1")
        if max_new_per_hour < 1:
            raise ValueError("max_new_per_hour must be at least 1")
        self.path = Path(path)
        self._scrub = scrub
        self._max_records = max_records
        self._max_new = max_new_per_hour
        self._clock = clock
        self._lock = threading.Lock()
        self._recent: deque[float] = deque()
        self._warned = False

    def load(self) -> list[Record]:
        """The records in the file, oldest first. A missing file is empty; an unreadable line is skipped.

        This is for dedupe, tests and a person's own inspection. Nothing here acts on what it returns.
        Raises ``OSError`` if the file exists but cannot be read.
        """
        try:
            raw = self.path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return []
        records: list[Record] = []
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                rec = _coerce(json.loads(line))
            except ValueError:  # includes a truncated last line
                continue
            if rec is not None:
                records.append(rec)
        return records

    def record(
        self,
        kind: str,
        summary: str,
        *,
        tool: str | None = None,
        detail: str | None = None,
        source: str = "agent",
        server: str,
        version: str,
    ) -> dict[str, Any]:
        """Save a report, or count it against an identical one. Never raises for I/O or a bad scrub.

        Returns a dict with ``saved`` (bool), ``status`` and ``message`` (text a tool can pass on).
        ``status`` is ``"new"`` or ``"duplicate"`` (both ``saved``, with ``record`` and ``occurrences``),
        or ``"rejected"`` (bad ``kind``, ``source`` or empty ``summary``), ``"refused"`` (too many new
        records this hour) or ``"error"`` (could not scrub or write), none of which write anything.
        """
        kind_key, source_key = str(kind).strip().lower(), str(source).strip().lower()
        if kind_key not in KINDS:
            return self._no("rejected", f"kind must be one of: {', '.join(KINDS)}.")
        if source_key not in SOURCES:
            return self._no("rejected", f"source must be one of: {', '.join(SOURCES)}.")
        try:
            fields = self._fields(summary, tool, detail, server, version)
        except Exception as exc:  # a broken scrub must stop the write, whatever it raised
            return self._failed("scrub", exc)
        if not fields["summary"]:
            return self._no("rejected", "A summary is required.")

        with self._lock:
            now = self._clock()
            try:
                records = self.load()
                key = (kind_key, fields["tool"], _norm(fields["summary"]))
                existing = next((r for r in records if (r["kind"], r["tool"], _norm(r["summary"])) == key), None)
                if existing is not None:
                    existing["occurrences"] += 1
                    existing["last_seen"] = _stamp(now)
                    saved, status = existing, "duplicate"
                else:
                    while self._recent and self._recent[0] <= now - _WINDOW:
                        self._recent.popleft()
                    if len(self._recent) >= self._max_new:
                        return self._no("refused", "Too many feedback reports were saved this hour; try again later.")
                    stamp = _stamp(now)
                    saved = {
                        "kind": kind_key,
                        **fields,
                        "source": source_key,
                        "first_seen": stamp,
                        "last_seen": stamp,
                        "occurrences": 1,
                    }
                    records = [*records, saved][-self._max_records :]
                    status = "new"
                self._write(records)
            except (OSError, ValueError) as exc:
                return self._failed("write", exc)
            if status == "new":
                self._recent.append(now)
            self._warned = False
        note = "Saved on this machine only."
        if status == "duplicate":
            note = f"Already saved, now seen {saved['occurrences']} times."
        return {
            "saved": True,
            "status": status,
            "occurrences": saved["occurrences"],
            "record": dict(saved),
            "message": note,
        }

    def _fields(self, summary: str, tool: str | None, detail: str | None, server: str, version: str) -> Record:
        scrub = self._scrub
        tool_name = _valid_tool(tool.strip()) if isinstance(tool, str) else None
        if tool_name is not None and scrub(tool_name) != tool_name:
            tool_name = None  # something that scrubs differently is not a tool name
        return {
            "tool": tool_name,
            "summary": _prepare(summary, scrub, multiline=False, cap=MAX_SUMMARY),
            "detail": (_prepare(detail, scrub, multiline=True, cap=MAX_DETAIL) or None) if detail else None,
            "server": _prepare(server, scrub, multiline=False, cap=MAX_SHORT),
            "version": _prepare(version, scrub, multiline=False, cap=MAX_SHORT),
        }

    def _write(self, records: list[Record]) -> None:
        """Replace the file atomically; the temp file is created owner-only (0600 where there are modes)."""
        parent = self.path.parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".feedback-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                for rec in records:
                    fh.write(json.dumps(rec, ensure_ascii=True) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def _failed(self, what: str, exc: BaseException) -> dict[str, Any]:
        """Log the first failure of a streak (never the report text), and say nothing was saved."""
        if not self._warned:
            self._warned = True
            # A scrub's error can quote the text it was given, the report itself: log only its type.
            detail = type(exc).__name__ if what == "scrub" else f"{type(exc).__name__}: {exc}"
            log.warning("feedback not saved (%s failed): %s", what, detail)
        return self._no("error", "The feedback could not be saved; carry on without it.")

    @staticmethod
    def _no(status: str, message: str) -> dict[str, Any]:
        return {"saved": False, "status": status, "message": message}


def issue_url(repo_url: str, record: Record) -> str:
    """A prefilled "new issue" link for ``record`` (as returned by :meth:`FeedbackStore.record`).

    ``<repo_url>/issues/new?title=...&body=...``, percent-encoded. The body ends with
    :data:`REVIEW_NOTE`, and the whole link is kept within :data:`MAX_URL_LENGTH` by cutting the
    detail. The record is cleaned and capped again here (it may have come from a hand-edited
    file), but not scrubbed: scrubbing happened when it was recorded. Nothing is sent: the person
    chooses whether to open the link. ``repo_url`` must be a plain ``https://`` address.
    """
    base = repo_url.rstrip("/")
    if len(base) > _MAX_REPO_URL or not _REPO_RE.fullmatch(base):
        raise ValueError("repo_url must be a plain https:// URL, such as https://github.com/owner/repo")

    def line(key: str, cap: int) -> str:
        value = record.get(key)
        return _clean(value[:_MAX_INPUT], multiline=False)[:cap] if isinstance(value, str) else ""

    kind = record.get("kind") if record.get("kind") in KINDS else "bug"
    tool = _valid_tool(record.get("tool"))
    summary = line("summary", MAX_SUMMARY)
    detail = record.get("detail")
    detail_text = _clean(detail[:_MAX_INPUT], multiline=True)[:MAX_DETAIL].rstrip() if isinstance(detail, str) else ""
    server = " ".join(p for p in (line("server", MAX_SHORT), line("version", MAX_SHORT)) if p)
    count = record.get("occurrences")
    seen = f"{count} time{'s' if count != 1 else ''}" if isinstance(count, int) and count > 0 else ""
    last = line("last_seen", MAX_SHORT)
    if last:
        seen = f"{seen}, most recently {last}" if seen else f"last seen {last}"

    head = [f"- Kind: {kind}"]
    if tool:
        head.append(f"- Tool: `{tool}`")
    if server:
        head.append(f"- Server: {server}")
    if line("source", 20) in SOURCES:
        head.append(f"- Reported by: {line('source', 20)}")
    if seen:
        head.append(f"- Seen: {seen}")
    main = "\n".join(head) + "\n\n" + summary + ("\n\n" + detail_text if detail_text else "")

    title = f"[{kind}] {tool + ': ' if tool else ''}{summary}"[:MAX_TITLE].rstrip()
    prefix = f"{base}/issues/new?title={quote(title, safe='')}&body="
    tail = "\n\n" + REVIEW_NOTE
    if len(prefix) + len(quote(main + tail, safe="")) <= MAX_URL_LENGTH:
        return prefix + quote(main + tail, safe="")

    budget = MAX_URL_LENGTH - len(prefix) - len(quote(_TRUNCATED + tail, safe=""))
    lo, hi = 0, len(main)  # the longest cut of `main` whose encoding fits the budget
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(quote(main[:mid], safe="")) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return prefix + quote(main[:lo].rstrip() + _TRUNCATED + tail, safe="")
