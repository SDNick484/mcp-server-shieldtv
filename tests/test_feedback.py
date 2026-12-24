"""Tests for the local feedback record and the prefilled issue link.

Shared by the sibling servers along with feedback.py; only the package name in
the import below differs between repos. Change it in mcp-server-shared, not in
a copy, then sync.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import stat
import sys
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

import shieldtv_mcp.feedback as feedback_mod
from shieldtv_mcp.feedback import (
    DESCRIPTION,
    KINDS,
    MAX_DETAIL,
    MAX_SUMMARY,
    MAX_URL_LENGTH,
    REVIEW_NOTE,
    SOURCES,
    FeedbackStore,
    issue_url,
)

REPO = "https://github.com/example/mcp-server-tv"


def fake_scrub(text: str) -> str:
    """Easy to assert on: every SECRET (a stand-in for a password or an address) becomes [x]."""
    return text.replace("SECRET", "[x]")


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_store(tmp_path: Path, clock: Clock | None = None, **kwargs: Any) -> FeedbackStore:
    return FeedbackStore(tmp_path / "feedback.jsonl", scrub=fake_scrub, clock=clock or Clock(), **kwargs)


def rec(store: FeedbackStore, summary: str = "set_input has no way to pick HDMI 2", **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("server", "mcp-server-tv")
    kwargs.setdefault("version", "1.2.3")
    return store.record("improvement", summary, **kwargs)


def lines(store: FeedbackStore) -> list[str]:
    return store.path.read_text(encoding="utf-8").splitlines()


def test_round_trip_to_the_file_and_back(tmp_path: Path):
    store = make_store(tmp_path)
    out = rec(store, tool="set_input", detail="Had to list inputs and send a key press instead.", source="user")

    assert out["saved"] is True
    assert out["status"] == "new"
    assert out["occurrences"] == 1
    saved = out["record"]
    assert saved == {
        "kind": "improvement",
        "tool": "set_input",
        "summary": "set_input has no way to pick HDMI 2",
        "detail": "Had to list inputs and send a key press instead.",
        "source": "user",
        "server": "mcp-server-tv",
        "version": "1.2.3",
        "first_seen": "2027-01-15T08:00:00Z",
        "last_seen": "2027-01-15T08:00:00Z",
        "occurrences": 1,
    }
    assert [json.loads(line) for line in lines(store)] == [saved]
    # A fresh store on the same file sees the same thing.
    assert make_store(tmp_path).load() == [saved]


def test_load_of_a_missing_file_is_empty(tmp_path: Path):
    assert make_store(tmp_path).load() == []


def test_parent_directories_are_created(tmp_path: Path):
    store = FeedbackStore(tmp_path / "state" / "deeper" / "feedback.jsonl", scrub=fake_scrub, clock=Clock())
    assert rec(store)["saved"] is True
    assert len(store.load()) == 1


def test_same_kind_tool_and_summary_counts_against_the_existing_record(tmp_path: Path):
    clock = Clock()
    store = make_store(tmp_path, clock)
    first = rec(store, "Error  was unhelpful!", tool="power_on")
    clock.now += 90

    again = rec(store, "error was UNHELPFUL", tool="power_on")

    assert again["saved"] is True
    assert again["status"] == "duplicate"
    assert again["occurrences"] == 2
    [only] = store.load()
    assert only["occurrences"] == 2
    assert only["first_seen"] == first["record"]["first_seen"]
    assert only["last_seen"] == "2027-01-15T08:01:30Z"
    assert only["summary"] == "Error  was unhelpful!".replace("  ", " ")
    assert len(lines(store)) == 1


def test_a_different_kind_or_tool_is_a_new_record(tmp_path: Path):
    store = make_store(tmp_path)
    assert rec(store, "same words", tool="a")["status"] == "new"
    assert rec(store, "same words", tool="b")["status"] == "new"
    assert rec(store, "same words")["status"] == "new"
    assert store.record("bug", "same words", tool="a", server="s", version="1")["status"] == "new"
    assert len(store.load()) == 4


def test_duplicates_are_judged_after_scrubbing(tmp_path: Path):
    store = make_store(tmp_path)
    assert rec(store, "login to 192.0.2.9 failed with SECRET")["status"] == "new"
    assert rec(store, "login to 192.0.2.9 failed with SECRET")["status"] == "duplicate"
    # Two summaries that differ only in what the scrub removes are the same report.
    store.record("bug", "token SECRET rejected", server="s", version="1")
    again = store.record("bug", "token [x] rejected", server="s", version="1")
    assert again["status"] == "duplicate"


def test_the_cap_drops_the_oldest_records(tmp_path: Path):
    clock = Clock()
    store = make_store(tmp_path, clock, max_records=3, max_new_per_hour=100)
    for i in range(5):
        clock.now += 1
        rec(store, f"problem number {i}")
    assert [r["summary"] for r in store.load()] == ["problem number 2", "problem number 3", "problem number 4"]
    assert len(lines(store)) == 3


def test_scrub_is_applied_to_free_text_in_the_file_and_the_url(tmp_path: Path):
    store = make_store(tmp_path)
    out = rec(
        store,
        "the SECRET leaked into the summary",
        detail="and SECRET into the detail, twice: SECRET",
        server="server-SECRET",
        version="1.SECRET",
    )
    saved = out["record"]
    assert saved["summary"] == "the [x] leaked into the summary"
    assert saved["detail"] == "and [x] into the detail, twice: [x]"
    assert saved["server"] == "server-[x]"
    assert saved["version"] == "1.[x]"
    on_disk = store.path.read_text(encoding="utf-8")
    assert "SECRET" not in on_disk
    url = issue_url(REPO, saved)
    assert "SECRET" not in url
    query = parse_qs(urlsplit(url).query)
    assert "the [x] leaked into the summary" in query["title"][0]
    assert "and [x] into the detail, twice: [x]" in query["body"][0]


def test_scrub_runs_after_control_characters_are_removed(tmp_path: Path):
    # A control character in the middle of a secret must not hide it from the scrub.
    store = make_store(tmp_path)
    out = rec(store, "SEC\x00RET in the middle")
    assert out["record"]["summary"] == "[x] in the middle"


def test_a_failing_scrub_writes_nothing(tmp_path: Path):
    def broken(text: str) -> str:
        raise RuntimeError("scrub blew up")

    store = FeedbackStore(tmp_path / "feedback.jsonl", scrub=broken, clock=Clock())
    out = rec(store)
    assert out["saved"] is False
    assert out["status"] == "error"
    assert not store.path.exists()


def test_a_failing_scrub_logs_its_type_not_its_message(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    # A scrub's error can quote the text it was given: the caller's report, which is never logged.
    def broken(text: str) -> str:
        raise ValueError(f"can't scrub {text!r}")

    store = FeedbackStore(tmp_path / "feedback.jsonl", scrub=broken, clock=Clock())
    with caplog.at_level(logging.WARNING):
        assert rec(store, "needle one")["status"] == "error"
    (warning,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "needle" not in warning.getMessage() and "ValueError" in warning.getMessage()


def test_a_scrub_returning_a_non_string_writes_nothing(tmp_path: Path):
    store = FeedbackStore(tmp_path / "feedback.jsonl", scrub=lambda text: None, clock=Clock())  # type: ignore[arg-type,return-value]
    out = rec(store)
    assert out["saved"] is False
    assert not store.path.exists()


def test_length_caps_and_control_characters(tmp_path: Path):
    store = make_store(tmp_path)
    nasty = "line one\r\nline\ttwo\x00\x07\x1b[31m‮evil​ end"
    out = rec(store, "x" * 5000, detail=nasty + "\n\n\n\n" + "y" * 20000, server="s" * 500, version="v" * 500)
    saved = out["record"]
    assert len(saved["summary"]) == MAX_SUMMARY
    assert len(saved["detail"]) <= MAX_DETAIL
    assert len(saved["server"]) <= 100
    assert len(saved["version"]) <= 100

    out2 = rec(store, "multi\nline\r\nsummary\twith\x00 junk", detail=nasty)
    assert out2["record"]["summary"] == "multi line summary with junk"
    detail = out2["record"]["detail"]
    assert detail == "line one\nline two[31mevil end"
    for ch in detail:
        assert ch == "\n" or ch.isprintable()


# Unicode's default-ignorable characters outside category "C", and others that draw nothing.
INVISIBLE = [
    *map(chr, [0x34F, 0x115F, 0x1160, 0x17B4, 0x17B5, *range(0x180B, 0x1810), 0x3164, *range(0xFE00, 0xFE10)]),
    *map(chr, [0xFFA0, 0xFFFC, 0x13441, 0x13442, 0x16FE4, 0x1BC9D, 0x1D159, *range(0xE0100, 0xE01F0)]),
]


def test_invisible_characters_cannot_carry_data(tmp_path: Path):
    hidden = "".join(INVISIBLE)
    fields = {name: f"a{hidden}b" for name in ("detail", "server", "version")}
    record = rec(make_store(tmp_path), f"a{hidden}b", **fields)["record"]
    assert [record[name] for name in ("summary", *fields)] == ["ab"] * 4
    # A record that was not made by the store is cleaned on its way into the link.
    dirty = saved_record(summary=f"a{hidden}b", **fields)
    assert issue_url(REPO, dirty) == issue_url(REPO, saved_record(summary="ab", **dict.fromkeys(fields, "ab")))


@pytest.mark.parametrize("ch", INVISIBLE[:40], ids=lambda ch: f"{ord(ch):04X}")
def test_an_invisible_character_cannot_hide_a_secret(tmp_path: Path, ch: str):
    record = rec(make_store(tmp_path), detail=f"x SEC{ch}RET y")["record"]
    assert record["detail"] == "x [x] y"


def test_which_space_was_used_does_not_survive(tmp_path: Path):
    spaces = [chr(n) for n in range(sys.maxunicode + 1) if unicodedata.category(chr(n)) == "Zs"] + ["\u2800"]
    detail = "".join(f"a{space}b\n" for space in spaces)
    assert rec(make_store(tmp_path), detail=detail)["record"]["detail"] == "\n".join(["a b"] * len(spaces))


def test_the_layout_of_a_detail_is_kept(tmp_path: Path):
    detail = 'Traceback:\n  File "x.py", line 3\n    g()\n\ninputs:\n  hdmi1:   Player\n- a\n  - b'
    record = rec(make_store(tmp_path), detail=detail)["record"]
    assert record["detail"] == detail
    assert detail in parse_qs(urlsplit(issue_url(REPO, record)).query)["body"][0].replace("\r\n", "\n")


def test_an_empty_detail_is_stored_as_none(tmp_path: Path):
    store = make_store(tmp_path)
    assert rec(store, detail="  \n\x00 ")["record"]["detail"] is None
    assert rec(store, "another one")["record"]["detail"] is None


@pytest.mark.parametrize("bad", ["set input", "tool;rm", "", "a" * 65, "tøøl", "x/y", "a\nb"])
def test_a_tool_that_does_not_look_like_a_tool_name_is_dropped(tmp_path: Path, bad: str):
    store = make_store(tmp_path)
    out = rec(store, tool=bad)
    assert out["saved"] is True
    assert out["record"]["tool"] is None


def test_whitespace_around_a_tool_name_is_tolerated(tmp_path: Path):
    assert rec(make_store(tmp_path), tool=" set_input\n")["record"]["tool"] == "set_input"


def test_a_tool_name_the_scrub_would_change_is_dropped(tmp_path: Path):
    store = make_store(tmp_path)
    assert rec(store, tool="tokenSECRET")["record"]["tool"] is None
    assert rec(store, "other", tool="set_input_2")["record"]["tool"] == "set_input_2"


def test_bad_kind_source_or_summary_is_rejected_without_writing(tmp_path: Path):
    store = make_store(tmp_path)
    assert store.record("complaint", "x", server="s", version="1")["status"] == "rejected"
    assert store.record("bug", "x", source="robot", server="s", version="1")["status"] == "rejected"
    assert store.record("bug", "  \x00\n ", server="s", version="1")["status"] == "rejected"
    for out in (
        store.record("complaint", "x", server="s", version="1"),
        store.record("bug", "   ", server="s", version="1"),
    ):
        assert out["saved"] is False
        assert out["message"]
    assert not store.path.exists()
    assert set(KINDS) == {"bug", "improvement", "feature"}
    assert set(SOURCES) == {"agent", "user"}


def test_kind_and_source_are_case_insensitive(tmp_path: Path):
    store = make_store(tmp_path)
    out = store.record(" Bug ", "x", source="USER", server="s", version="1")
    assert out["record"]["kind"] == "bug"
    assert out["record"]["source"] == "user"


def test_flood_guard_limits_new_records_per_hour_by_the_injected_clock(tmp_path: Path):
    clock = Clock()
    store = make_store(tmp_path, clock, max_new_per_hour=2)
    assert rec(store, "one")["status"] == "new"
    clock.now += 600
    assert rec(store, "two")["status"] == "new"
    clock.now += 600

    refused = rec(store, "three")
    assert refused["saved"] is False
    assert refused["status"] == "refused"
    assert refused["message"]
    assert [r["summary"] for r in store.load()] == ["one", "two"]

    # A repeat of something already recorded adds no line, so the guard lets it through.
    assert rec(store, "two")["status"] == "duplicate"

    # An hour after the first one, a slot frees up (the second is still inside the window).
    clock.now = 1_800_000_000.0 + 3600
    assert rec(store, "three")["status"] == "new"
    assert rec(store, "four")["status"] == "refused"
    clock.now += 3600
    assert rec(store, "four")["status"] == "new"


def test_a_write_failure_is_reported_logged_once_and_never_raised(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    blocker = tmp_path / "blocker"
    blocker.write_text("a regular file where a directory should be")
    store = FeedbackStore(blocker / "feedback.jsonl", scrub=fake_scrub, clock=Clock())
    with caplog.at_level(logging.WARNING):
        first = rec(store, "needle one")
        second = rec(store, "needle two")
    assert first["saved"] is False
    assert first["status"] == "error"
    assert second["saved"] is False
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    # The report text is logged by whoever reads the log, so it must not be in the warning.
    assert "needle" not in warnings[0].getMessage()


def test_a_failed_write_does_not_use_up_the_flood_allowance(tmp_path: Path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    store = FeedbackStore(blocker / "feedback.jsonl", scrub=fake_scrub, clock=Clock(), max_new_per_hour=1)
    assert rec(store, "one")["status"] == "error"
    assert rec(store, "two")["status"] == "error"


def test_a_failed_rewrite_leaves_the_old_file_and_no_stray_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = make_store(tmp_path)
    rec(store, "one")
    before = store.path.read_bytes()

    def broken(*args: Any) -> None:
        raise OSError("disk says no")

    monkeypatch.setattr(feedback_mod.os, "replace", broken)
    assert rec(store, "two")["saved"] is False
    monkeypatch.undo()
    assert store.path.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["feedback.jsonl"]


def test_a_failed_cleanup_does_not_hide_the_write_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = make_store(tmp_path)

    def broken(*args: Any) -> None:
        raise OSError("disk says no")

    monkeypatch.setattr(feedback_mod.os, "replace", broken)
    monkeypatch.setattr(feedback_mod.os, "unlink", broken)
    out = rec(store, "one")
    monkeypatch.undo()
    assert out["saved"] is False
    assert out["status"] == "error"
    assert not store.path.exists()


def test_the_loader_tolerates_a_truncated_last_line_and_other_junk(tmp_path: Path):
    store = make_store(tmp_path)
    good = rec(store, "kept one")["record"]
    rec(store, "kept two")
    with store.path.open("a", encoding="utf-8") as fh:
        fh.write("\n")
        fh.write("not json at all\n")
        fh.write('["a", "list"]\n')
        fh.write('{"kind": "nonsense", "summary": "bad kind"}\n')
        fh.write('{"kind": "bug", "summary": 7}\n')
        fh.write('{"kind": "bug", "summary": "cut off mid-wri')  # truncated, no newline

    loaded = store.load()
    assert [r["summary"] for r in loaded] == ["kept one", "kept two"]
    assert loaded[0] == good

    # The next write works from the readable records and leaves a clean file.
    assert rec(store, "kept three")["status"] == "new"
    assert [json.loads(line)["summary"] for line in lines(store)] == ["kept one", "kept two", "kept three"]


def test_the_loader_survives_bytes_that_are_not_utf8(tmp_path: Path):
    store = make_store(tmp_path)
    rec(store, "kept")
    with store.path.open("ab") as fh:
        fh.write(b'{"kind": "bug", "summary": "\xff\xfe broken"')
    assert [r["summary"] for r in store.load()] == ["kept"]


def test_a_stored_record_with_missing_fields_is_filled_in(tmp_path: Path):
    path = tmp_path / "feedback.jsonl"
    path.write_text(json.dumps({"kind": "bug", "summary": "hand written"}) + "\n", encoding="utf-8")
    store = FeedbackStore(path, scrub=fake_scrub, clock=Clock())
    [loaded] = store.load()
    assert loaded["occurrences"] == 1
    assert loaded["tool"] is None
    assert store.record("bug", "hand written", server="s", version="1")["status"] == "duplicate"


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX only; the siblings' CI also runs on Windows")
def test_the_file_is_owner_only(tmp_path: Path):
    old_umask = os.umask(0o022)
    try:
        store = make_store(tmp_path)
        rec(store, "one")
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
        # A rewrite (a duplicate, or the cap) keeps it that way, even if someone loosened it.
        store.path.chmod(0o644)
        rec(store, "one")
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    finally:
        os.umask(old_umask)


def test_constructor_rejects_nonsense_limits(tmp_path: Path):
    with pytest.raises(ValueError):
        make_store(tmp_path, max_records=0)
    with pytest.raises(ValueError):
        make_store(tmp_path, max_new_per_hour=0)


def saved_record(**overrides: Any) -> dict[str, Any]:
    base = {
        "kind": "bug",
        "tool": "set_input",
        "summary": "set_input fails for tv-1",
        "detail": "Error was just 'failed'.",
        "source": "agent",
        "server": "mcp-server-tv",
        "version": "1.2.3",
        "first_seen": "2027-01-15T08:00:00Z",
        "last_seen": "2027-01-15T09:00:00Z",
        "occurrences": 3,
    }
    base.update(overrides)
    return base


def test_issue_url_is_a_percent_encoded_new_issue_link():
    url = issue_url(REPO + "/", saved_record())
    parts = urlsplit(url)
    assert url.startswith(REPO + "/issues/new?title=")
    assert parts.path == "/example/mcp-server-tv/issues/new"
    assert " " not in url
    assert "\n" not in url
    query = parse_qs(parts.query, strict_parsing=True)
    assert sorted(query) == ["body", "title"]
    title = query["title"][0]
    assert "set_input fails for tv-1" in title
    assert "bug" in title.lower()
    body = query["body"][0]
    for expected in ("set_input", "set_input fails for tv-1", "Error was just 'failed'.", "mcp-server-tv", "1.2.3"):
        assert expected in body
    assert "3" in body  # the count
    assert body.endswith(REVIEW_NOTE)
    assert "read" in REVIEW_NOTE.lower()


def test_issue_url_encodes_characters_that_would_break_a_query_string():
    record = saved_record(summary="a&b=c#d%e+f ünï \U0001f600", detail="x\n&body=injected\n# heading\n`code`")
    url = issue_url(REPO, record)
    assert "#" not in url
    assert url.count("&") == 1  # only the separator between title and body
    assert url.count("=") == 2  # only title= and body=
    assert "\n" not in url
    assert url.isascii()
    query = parse_qs(urlsplit(url).query, strict_parsing=True)
    assert "a&b=c#d%e+f ünï \U0001f600" in query["title"][0]
    assert "&body=injected" in query["body"][0]


def test_issue_url_works_with_a_minimal_record():
    url = issue_url(REPO, saved_record(tool=None, detail=None, occurrences=1))
    body = parse_qs(urlsplit(url).query)["body"][0]
    assert "None" not in body
    assert body.endswith(REVIEW_NOTE)


def test_issue_url_caps_its_length_and_keeps_the_review_note():
    record = saved_record(summary="s" * MAX_SUMMARY, detail="é\n&" * 5000)
    url = issue_url(REPO, record)
    assert len(url) <= MAX_URL_LENGTH
    assert MAX_URL_LENGTH <= 6000  # comfortably under what browsers and GitHub accept
    query = parse_qs(urlsplit(url).query, strict_parsing=True)
    assert query["body"][0].endswith(REVIEW_NOTE)
    assert "truncated" in query["body"][0]


def test_issue_url_copes_with_a_sparse_record():
    url = issue_url(REPO, {"kind": "nonsense", "summary": "just this", "last_seen": "2027-01-15T09:00:00Z"})
    query = parse_qs(urlsplit(url).query)
    assert query["title"] == ["[bug] just this"]
    body = query["body"][0]
    assert "- Seen: last seen 2027-01-15T09:00:00Z" in body
    assert "Reported by" not in body
    assert "Server" not in body
    sparse = parse_qs(urlsplit(issue_url(REPO, {"summary": "bare"})).query)["body"][0]
    assert "Seen" not in sparse


def test_issue_url_leaves_a_short_body_alone():
    body = parse_qs(urlsplit(issue_url(REPO, saved_record())).query)["body"][0]
    assert "truncated" not in body


def test_issue_url_cleans_a_record_that_was_not_made_by_the_store():
    # issue_url is handed a dict; a hand-edited line in the file must not smuggle control characters
    # or an unbounded body into the link.
    record = saved_record(summary="evil\x00\x1b[2J" + "z" * 1000, detail="d" * 100_000, tool="bad tool!")
    url = issue_url(REPO, record)
    assert len(url) <= MAX_URL_LENGTH
    assert "%00" not in url
    assert "%1B" not in url.upper()
    assert "bad%20tool" not in url


@pytest.mark.parametrize(
    "repo",
    ["http://github.com/example/x", "github.com/example/x", "https://", "javascript:alert(1)", "https://x y/z", ""],
)
def test_issue_url_refuses_a_repo_url_that_is_not_plain_https(repo: str):
    with pytest.raises(ValueError):
        issue_url(repo, saved_record())


def test_description_tells_the_model_when_and_when_not_to_call():
    text = DESCRIPTION.lower()
    assert "work around" in text or "worked around" in text
    assert "person asks" in text
    assert "not after every call" in text
    assert "unreachable" in text
    for word in ("passwords", "tokens", "addresses", "personal"):
        assert word in text
    assert "nothing is sent" in text


def test_the_module_imports_only_the_standard_library():
    tree = ast.parse(Path(feedback_mod.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "no relative imports: the file has to work in any package"
            imported.add((node.module or "").split(".")[0])
    assert imported <= set(sys.stdlib_module_names)
