# SPDX-License-Identifier: AGPL-3.0-only
"""read_whole_window() against the host's own journal, read-only — windows away from the
live tail, so lines appended meanwhile cannot shift them."""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import itertools
import shlex
import re
import time

import pytest
from pathlib import Path
from systemd import journal

from dataclasses import replace

from gannet.hsm.engine import TestEngine
from gannet.vdom.server.scroll_ninja import Cancel, Cancelled, Head, Move, Seek, Tail, Window
from journalist.census import read_newest_us, read_oldest_us
from journalist.load import IndexLoad, list_journal_files, read_last_time
from journalist.ram_index import Budget, Fill, RamIndex
from journalist.view_url import rule_from_query_string
from gannet.websocket.file_reply import ClientLeft, PageClient
from journalist.source import ALL_PRIORITIES, DEFAULT_CHANNEL, open_search_view, plan_candidates, MERGE_FLAGS, RuleMatcher, compose_line, AREA_WINDOWS, Steps, read_entries, SliceWait, View, ViewIdle, Query, ScanMeter, LastTail, compose_read_title, apply_query, read_entry_catalog, read_entry_fields, read_tail, read_window, read_whole_window

_ALL = Query(priorities=ALL_PRIORITIES, this_boot=False, picks=frozenset(), excludes=frozenset(), filtered=False, since_us=0, until_us=0, greps=(), grep_regex=False)
_ROWS = 20


@pytest.fixture
def reader():
    r = journal.Reader(MERGE_FLAGS)
    apply_query(r, _ALL)
    yield r
    r.close()


def _cursors(w) -> list[str]:
    return [line.cursor for line in w.lines]


def test_tail_is_full_ascending_and_at_end(reader):
    w = read_whole_window(reader, Tail(_ALL, _ROWS))
    assert len(w.lines) == _ROWS
    assert w.at_end
    assert not w.at_head
    ts = [int(line.attrs["ts"]) for line in w.lines]
    assert ts == sorted(ts)


def test_head_starts_at_the_first_entry_and_is_not_at_end(reader):
    w = read_whole_window(reader, Head(_ALL, _ROWS))
    reader.seek_head()
    assert w.lines[0].cursor == reader.get_next()["__CURSOR"]
    assert len(w.lines) == _ROWS
    assert w.at_head
    assert not w.at_end


def test_a_move_by_one_shifts_the_window_by_exactly_one_line(reader):
    first = read_whole_window(reader, Head(_ALL, _ROWS))
    second = read_whole_window(reader, Move(_ALL, first.lines[0].cursor, 1, _ROWS))
    assert _cursors(second)[:-1] == _cursors(first)[1:]
    assert not second.at_head


def test_moving_down_a_page_and_back_up_returns_the_same_window(reader):
    first = read_whole_window(reader, Head(_ALL, _ROWS))
    first = read_whole_window(reader, Move(_ALL, first.lines[0].cursor, 500, _ROWS))
    down = read_whole_window(reader, Move(_ALL, first.lines[0].cursor, _ROWS, _ROWS))
    assert _cursors(down)[0] not in _cursors(first)
    back = read_whole_window(reader, Move(_ALL, down.lines[0].cursor, -_ROWS, _ROWS))
    assert _cursors(back) == _cursors(first)


def test_a_big_move_lands_where_reading_every_line_does(reader):
    """skip_entries() steps and counts; read_entries converts each line: the same line either way."""
    tail = read_whole_window(reader, Tail(_ALL, _ROWS))
    for query in (_ALL, replace(_ALL, excludes=frozenset({("SYSLOG_IDENTIFIER", "systemd")}))):
        apply_query(reader, query)
        for delta in (-5000, -1):
            meter = ScanMeter()
            steps = Steps(reader, query, meter)
            reader.seek_cursor(tail.lines[0].cursor)
            _run(steps.read_next_entry())
            skipped = _run(steps.skip_entries(delta > 0, abs(delta)))
            reader.seek_cursor(tail.lines[0].cursor)
            _run(steps.read_next_entry())
            read = _run(read_entries(steps.read_previous_entry, abs(delta)))
            assert skipped["__CURSOR"] == read[-1]["__CURSOR"], f"{delta} with {sorted(query.excludes)}"


def test_moving_above_the_head_clamps_to_the_head(reader):
    head = read_whole_window(reader, Head(_ALL, _ROWS))
    up = read_whole_window(reader, Move(_ALL, head.lines[3].cursor, -100, _ROWS))
    assert _cursors(up) == _cursors(head)


def test_moving_above_a_searchs_first_line_reads_from_that_line(reader):
    first, *lines = read_whole_window(reader, Head(_ALL, 2000)).lines
    # a word the journal's first line lacks: the line above the search's first is not the journal's head
    word = next(w for line in lines for w in line.attrs["msg"].split()
                if len(w) > 5 and w.isalpha() and w.lower() not in first.attrs["msg"].lower())
    query = replace(_ALL, greps=(word,))
    head = read_whole_window(reader, Head(query, _ROWS))
    up = read_whole_window(reader, Move(query, head.lines[0].cursor, -5, _ROWS))
    assert _cursors(up) == _cursors(head), f"searching {word!r}"


def test_moving_past_the_tail_reads_the_tail_window(reader):
    tail = read_whole_window(reader, Tail(_ALL, _ROWS))
    past = read_whole_window(reader, Move(_ALL, tail.lines[0].cursor, 10_000, _ROWS))
    assert past.at_end
    assert len(past.lines) == _ROWS


def test_priority_query_keeps_only_that_level_and_above(reader):
    errors = replace(_ALL, priorities=range(4))
    apply_query(reader, errors)
    w = read_whole_window(reader, Tail(errors, _ROWS))
    assert w.lines, "no err-or-worse entries in this journal — the check proves nothing"
    assert all(int(line.attrs["prio"]) <= 3 for line in w.lines)


def test_an_excluded_identifier_is_skipped_and_the_window_stays_full(reader):
    head = read_whole_window(reader, Head(_ALL, _ROWS))
    gone = head.lines[0].attrs["ident"]
    query = replace(_ALL, excludes=frozenset({("SYSLOG_IDENTIFIER", gone)}))
    w = read_whole_window(reader, Head(query, _ROWS))
    assert len(w.lines) == _ROWS
    assert gone not in {line.attrs["ident"] for line in w.lines}


def test_picks_match_only_while_filtered(reader):
    head = read_whole_window(reader, Head(_ALL, _ROWS))
    unit = next(line.attrs["unit"] for line in head.lines if line.attrs["unit"])
    picks = frozenset({("_SYSTEMD_UNIT", unit)})
    apply_query(reader, replace(_ALL, picks=picks, filtered=True))
    assert {line.attrs["unit"] for line in read_whole_window(reader, Head(_ALL, _ROWS)).lines} == {unit}
    apply_query(reader, replace(_ALL, picks=picks))
    assert read_whole_window(reader, Head(_ALL, _ROWS)).lines == head.lines


def test_a_window_carries_the_area_around_it(reader):
    head = read_whole_window(reader, Head(_ALL, _ROWS))
    context = dict(head.context)
    assert context["area_from"] == head.lines[0].attrs["ts"]
    middle = read_whole_window(reader, Move(_ALL, head.lines[0].cursor, 10 * _ROWS, _ROWS))
    earlier = read_whole_window(reader, Move(_ALL, middle.lines[0].cursor, -AREA_WINDOWS * _ROWS, _ROWS))
    assert dict(middle.context)["area_from"] == earlier.lines[0].attrs["ts"]


def test_a_range_bounds_head_and_tail(reader):
    head = read_whole_window(reader, Head(_ALL, 200))
    since, until = int(head.lines[50].attrs["ts"]), int(head.lines[150].attrs["ts"])
    ranged = replace(_ALL, since_us=since, until_us=until)
    first = read_whole_window(reader, Head(ranged, _ROWS))
    assert int(first.lines[0].attrs["ts"]) >= since and first.at_head
    last = read_whole_window(reader, Tail(ranged, _ROWS))
    assert int(last.lines[-1].attrs["ts"]) <= until and last.at_end


def test_a_seek_to_a_cursor_marks_that_line_and_names_it_the_focus(reader):
    head = read_whole_window(reader, Head(_ALL, 300))
    target = head.lines[200]
    w = read_whole_window(reader, Seek(_ALL, f"c:{target.cursor}", 60))
    assert w.focus == target.cursor
    marked = [line for line in w.lines if line.attrs.get("mark") == "1"]
    assert [line.cursor for line in marked] == [target.cursor]
    assert w.lines.index(marked[0]) == 20
    position = read_whole_window(reader, Seek(_ALL, f"p:{target.attrs['ts']}", 60))
    assert not [line for line in position.lines if line.attrs.get("mark")]


def test_an_entry_lists_every_field_message_first(reader):
    line = read_whole_window(reader, Head(_ALL, _ROWS)).lines[3]
    fields = {field.name: field for field in read_entry_fields(reader, line.cursor)}
    assert list(fields)[0] == "MESSAGE"
    assert fields["__CURSOR"].text == line.cursor and not fields["__CURSOR"].pickable
    assert "_BOOT_ID" in fields


def test_every_pickable_field_matched_as_shown_finds_its_own_line(reader):
    line = read_whole_window(reader, Head(_ALL, _ROWS)).lines[3]
    fields = read_entry_fields(reader, line.cursor)
    boot = next(field for field in fields if field.name == "_BOOT_ID")
    assert boot.pickable and "-" not in boot.text, "the journal's text, not python-systemd's UUID"
    for field in fields:
        if field.pickable:
            r = journal.Reader(MERGE_FLAGS)
            r.add_match(**{field.name: field.text})
            r.seek_cursor(line.cursor)
            r.get_next()
            assert r.test_cursor(line.cursor), f"{field.name}={field.text!r} does not match its line"
            r.close()


# systemd's "job finished" (catalog's "Unit started"); every boot logs it
_JOB_DONE = "39f53479d3a045ac8e11786248231fbf"


def test_an_entry_with_a_catalogued_message_id_carries_what_journalctl_x_adds():
    r = journal.Reader(MERGE_FLAGS)
    r.add_match(MESSAGE_ID=_JOB_DONE)
    r.seek_tail()
    cursor = r.get_previous()["__CURSOR"]
    read_entry_fields(r, cursor)
    assert read_entry_catalog(r).startswith("Subject:")
    r.close()


def test_an_entry_without_a_message_id_has_no_catalog(reader):
    # the whole journal from its head: its oldest lines may all carry one (a run of coredumps)
    cursor = next(entry["__CURSOR"] for entry in reader if "MESSAGE_ID" not in entry)
    read_entry_fields(reader, cursor)
    assert read_entry_catalog(reader) == ""


def test_a_search_keeps_only_matching_messages_case_insensitive(reader):
    head = read_whole_window(reader, Head(_ALL, 200))
    word = next(w for line in head.lines for w in line.attrs["msg"].split() if len(w) > 5 and w.isalpha())
    w = read_whole_window(reader, Head(replace(_ALL, greps=(word.upper(),)), _ROWS))
    assert w.lines and all(word.lower() in line.attrs["msg"].lower() for line in w.lines)


def test_a_regex_search(reader):
    w = read_whole_window(reader, Head(replace(_ALL, greps=(r"^\w+ \d+",), grep_regex=True), 5))
    assert w.lines and all(re.match(r"\w+ \d+", line.attrs["msg"]) for line in w.lines)


def test_a_long_scan_pauses_instead_of_blocking(reader):
    meter = ScanMeter()
    reading = read_window(reader, Head(replace(_ALL, greps=("no line says this 7f3a9c",)), _ROWS), meter)
    pauses = 0
    for _ in reading:
        pauses += 1
        if pauses == 3:
            break
    assert pauses == 3, "a scan over thousands of unmatched lines yields between slices"
    assert meter.lines >= 3 * 200 and meter.lo_us < meter.hi_us, "the meter counts the scan and the time it spans"
    assert "lines/s" in meter.compose_note()


class _Posts:
    channels_db = None
    index = None  # RAM search off

    def __init__(self):
        self.posted = []

    def post(self, src, data, to_obj=None):
        self.posted.append(data)

    def asap(self, src, data, to_obj=None):
        self.posted.append(data)

    def watch_gen(self, fd, gen, label):
        return contextlib.nullcontext()


def test_a_cancel_drops_the_scan_in_progress_and_posts_it_once():
    source, receiver, engine = _Posts(), _Posts(), TestEngine()
    with View(engine, None, source, "ninja", receiver) as view:
        view.dispatch("ninja", Head(replace(_ALL, greps=("no line says this 7f3a9c",)), _ROWS))
        assert view.state is SliceWait, "still scanning"
        engine.fire_timer(view, SliceWait.TIMEOUT)
        assert view.state is SliceWait and engine.armed[view] == {SliceWait.TIMEOUT: 0.0}, "the next slice"
        view.dispatch("ninja", Cancel())
        assert view.state is ViewIdle and receiver.posted[-1] == Cancelled()
        assert engine.armed[view] == {}, "no slice comes after it"
        view.dispatch("ninja", Cancel())  # a second cancel: nothing out
        assert [p for p in receiver.posted if isinstance(p, (Cancelled, Window))] == [Cancelled()]


def test_a_view_keeps_its_search_while_the_terms_stay_and_closes_it_when_they_change():
    source, receiver = _Posts(), _Posts()
    source.index = RamIndex(Budget(1 << 30, "test"))
    with View(TestEngine(), None, source, "ninja", receiver) as view:
        view.dispatch("ninja", Tail(replace(_ALL, greps=("no line says this 7f3a9c",)), _ROWS))
        view.dispatch("ninja", Cancel())
        first_search = view.search
        view.dispatch("ninja", Tail(replace(_ALL, greps=("no line says this 7f3a9c",), priorities=range(4)), _ROWS))
        view.dispatch("ninja", Cancel())
        assert view.search is first_search, "another level, the same terms: the same search"
        view.dispatch("ninja", Tail(replace(_ALL, greps=("another 7f3a9c",)), _ROWS))
        view.dispatch("ninja", Cancel())
        assert [key[0] for key in source.index.searches] == ["another\\ 7f3a9c"], "the old terms' search dropped"
    assert source.index.searches == {}


def test_the_swept_span_covers_every_line_read_and_never_restarts_at_a_hit(reader):
    meter = ScanMeter()
    w = read_whole_window(reader, Head(_ALL, _ROWS))
    reading = read_window(reader, Move(_ALL, w.lines[0].cursor, 2 * _ROWS, _ROWS), meter)
    for _ in reading:
        pass
    ts = [int(line.attrs["ts"]) for line in w.lines]
    assert meter.lo_us <= ts[0], "the span starts where the read started, not at its last hit"
    assert meter.hits and min(meter.hits) >= meter.lo_us and max(meter.hits) <= meter.hi_us
    assert dict(meter.list_context())["swept"] == f"{meter.lo_us} {meter.hi_us}"


def test_a_repeated_live_tail_continues_exactly_where_the_last_one_ended(reader):
    big = read_whole_window(reader, Tail(_ALL, _ROWS + 4))
    old = Window(big.lines[:_ROWS], at_head=False, at_end=True)
    last = LastTail(_ALL, _ROWS, big.lines[_ROWS - 1].cursor, old)
    again, after = _run(read_tail(reader, Tail(_ALL, _ROWS), last, ScanMeter()))
    cursors = [line.cursor for line in again.lines]
    assert len(cursors) == _ROWS and again.at_end
    first_new = cursors.index(big.lines[_ROWS].cursor)
    assert cursors[first_new - 1] == big.lines[_ROWS - 1].cursor, "the new lines follow the old end, none skipped"
    assert cursors[first_new:first_new + 4] == [line.cursor for line in big.lines[_ROWS:]]
    assert after.end and after.window is again


def _run(reading):
    while True:
        try:
            next(reading)
        except StopIteration as done:
            return done.value


def test_a_long_read_is_titled_by_what_it_does():
    assert compose_read_title(_ALL) == "Reading the journal, all boots"
    assert compose_read_title(replace(_ALL, greps=("fail(ed|ure)",), grep_regex=True, this_boot=True)) == (
        "Scan search \u201cfail(ed|ure)\u201d (regex) in this boot")
    assert compose_read_title(replace(_ALL, greps=("oops",)), ram=True) == "RAM search \u201coops\u201d in all boots"


def test_the_service_keeps_its_search_lines_out_of_the_journal_it_searches():
    # each search's log line went to the journal, matched, and the tail searched again every 0.5 s
    unit = (Path(__file__).parent / "journalist.service").read_text()
    args = shlex.split(next(line for line in unit.splitlines() if line.startswith("ExecStart=")))
    levels = {}
    for at, arg in enumerate(args):
        if arg == "--log":
            names = itertools.takewhile(lambda a: not a.startswith("--"), args[at + 2:])
            levels.update(dict.fromkeys(names, args[at + 1]))
    assert levels.get("journalist.source") == "WARNING", levels


def test_a_row_carries_a_message_with_tabs_and_line_breaks_on_one_line():
    # a tab or a line break in a row's tag ended the server (VDOM asserts a tag is one line)
    entry = {"__CURSOR": "c", "__REALTIME_TIMESTAMP": datetime.fromtimestamp(1, timezone.utc),
             "MESSAGE": "EXIT\tNO_ERROR\r\nTraceback:\n  File x.py"}
    assert compose_line(entry).attrs["msg"] == "EXIT NO_ERROR  ⏎ Traceback: ⏎   File x.py"


def test_a_line_without_a_priority_shows_as_debug_as_the_filter_has_it():
    entry = {"__CURSOR": "c", "__REALTIME_TIMESTAMP": datetime.fromtimestamp(1, timezone.utc), "MESSAGE": "x"}
    shown = int(compose_line(entry).attrs["prio"])
    assert shown == 7
    assert RuleMatcher(rule_from_query_string("level=debug")).matches_line({"MESSAGE": b"x"}, "x")


class _OpenFlags(journal._Reader):
    """Records the flags python-systemd's Reader hands to sd_journal_open."""

    def __init__(self, flags, path, files, namespace):
        self.open_flags = flags
        super().__init__(flags, path, files, namespace)


class _FlagsReader(journal.Reader, _OpenFlags):
    pass


def test_a_bare_reader_opens_this_machine_only_and_merge_flags_open_every_machine():
    """journal.Reader() is LOCAL_ONLY: /var/log/journal/remote/ is skipped, as journalctl
    without --merge. MERGE_FLAGS clears it."""
    with _FlagsReader() as bare, _FlagsReader(MERGE_FLAGS) as merged:
        assert bare.open_flags == journal.LOCAL_ONLY
        assert not merged.open_flags & journal.LOCAL_ONLY


def _channel_query(*rules: str, **changes) -> Query:
    channel = replace(DEFAULT_CHANNEL, id=1, rules=tuple(map(rule_from_query_string, rules)))
    return replace(_ALL, channel=channel, **changes)


@pytest.mark.parametrize("rules, changes, keeps", [
    (("prio=err", "pick=ident%3Asystemd"), {}, lambda prio, ident, msg: prio <= 3 or ident == "systemd"),
    (("prio=err", "pick=ident%3Asystemd"), {"priorities": range(5)},
     lambda prio, ident, msg: prio <= 4 and (prio <= 3 or ident == "systemd")),
    ((), {"priorities": frozenset({6})}, lambda prio, ident, msg: prio == 6),
    ((), {"priorities": frozenset({3, 6})}, lambda prio, ident, msg: prio in (3, 6)),
    ((), {"priorities": frozenset({7})}, lambda prio, ident, msg: prio == 7),
    (("level=err&level=notice", "level=debug&pick=ident%3Asystemd"), {},
     lambda prio, ident, msg: prio in (3, 5) or (prio == 7 and ident == "systemd")),
    (("pick=ident%3Asystemd&q=start&q=service&match=all",), {},
     lambda prio, ident, msg: ident == "systemd" and "start" in msg and "service" in msg),
    (("q=failed", "pick=ident%3Akernel"), {}, lambda prio, ident, msg: "failed" in msg or ident == "kernel"),
    (("pick=ident%3Asystemd&exclude=ident%3Asystemd", "q=started&exclude=ident%3Asystemd"), {"greps": ("a",)},
     lambda prio, ident, msg: "started" in msg and ident != "systemd" and "a" in msg),
])
def test_a_channel_keeps_what_a_plain_walk_with_its_rules_keeps(reader, rules, changes, keeps):
    """Over the oldest lines, away from the live tail; the walk reads every line and no match."""
    reader.seek_head()
    expected, until_us = [], 0
    for _ in range(30_000):
        if not reader._next():
            break
        raw = reader._get_all()
        until_us = reader._get_realtime()
        ident = raw.get("SYSLOG_IDENTIFIER", b"")
        message = raw.get("MESSAGE", b"")
        if isinstance(ident, bytes) and isinstance(message, bytes):
            if keeps(int(raw.get("PRIORITY", b"7")), ident.decode("utf-8", "replace"), message.decode("utf-8", "replace").lower()):
                expected.append(reader._get_cursor())
    query = _channel_query(*rules, until_us=until_us, **changes)
    apply_query(reader, query)
    window = read_whole_window(reader, Head(query, 200))
    got = _cursors(window)
    assert got == expected[:len(got)] and len(got) == min(200, len(expected))


def test_a_search_jumps_only_when_every_kept_line_is_a_candidate():
    def plan(query):
        candidates = plan_candidates(query)
        return [p.pattern for p in candidates.patterns], len(candidates.pick_rules)

    assert plan(_channel_query("q=a", "pick=ident%3Ax")) == (["a"], 1)
    assert plan(_channel_query("q=a", "q=b&prio=err")) == (["a", "b"], 0)
    assert plan(_channel_query("pick=ident%3Ax", greps=("z",))) == (["z"], 0)
    assert plan(_channel_query("q=a", "exclude=ident%3Ax")) == ([], 0), "a rule of excludes keeps almost any line"
    assert plan(_channel_query("q=a", "level=debug")) == ([], 0), "a line without a PRIORITY is debug: no match finds it"
    assert plan(_ALL) == ([], 0)


def _whole_index() -> RamIndex:
    index = RamIndex(Budget(1 << 30, "test"))
    start_us = read_newest_us()
    fill = Fill(index, read_oldest_us(), start_us)
    files = {path: min(read_last_time(path), start_us) for path in list_journal_files()}
    IndexLoad(files, start_us, lambda part: None, index).start().join()
    fill.finish_filling()
    return index


def test_a_mixed_channel_through_ram_shows_what_the_scan_shows_and_reads_fewer_lines(reader):
    index = _whole_index()
    query = _channel_query("prio=crit&exclude=ident%3Aakonadiserver", "q=Failed+with+result&pick=ident%3Asystemd",
                           until_us=index.read_covered_span()[1] - 1)
    apply_query(reader, query)
    search = open_search_view(index, plan_candidates(query))
    read_lines = []
    for request in (Tail(query, 50), Head(query, 50)):
        steps = {}
        for name, view in (("scan", None), ("ram", search)):
            meter = ScanMeter(view)
            reading = read_window(reader, request, meter)
            while True:
                try:
                    next(reading)
                except StopIteration as done:
                    steps[name] = (_cursors(done.value), meter.lines)
                    break
        assert steps["ram"][0] == steps["scan"][0]
        assert steps["ram"][1] <= steps["scan"][1]
        read_lines.append((steps["ram"][1], steps["scan"][1]))
    assert sum(ram for ram, _ in read_lines) < sum(scan for _, scan in read_lines)
    search.close()


def test_a_whole_read_ends_when_its_client_left(reader):
    """level=debug has no match in the journal: every line is read, a pause each SCAN_CHUNK of them."""
    query = replace(_ALL, priorities=frozenset({7}), greps=("no line holds this text 7f3a",))
    client = PageClient()
    client.has_left = True
    started = time.monotonic()
    with pytest.raises(ClientLeft):
        read_whole_window(reader, Tail(query, _ROWS), client=client)
    assert time.monotonic() - started < 1
