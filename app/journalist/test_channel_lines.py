# SPDX-License-Identifier: AGPL-3.0-only
"""The ranges against plain Python sets; the store, its eviction and the jumps against a journal of
three sequences whose times interleave, written from the host's own lines."""

from __future__ import annotations

import os
import random
import re
import subprocess
import time
from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

import pytest
from systemd import journal

import journalist.census as census_module
import journalist.channel_lines as channel_lines_module
import journalist.channels as channels_module
import journalist.load as load_module
import journalist.source as source_module
import journalist.view_md as view_md_module
from gannet import ipc
from gannet.db.db import release_all_databases
from gannet.linux import mqueue
from gannet.vdom.server.scroll_ninja import Close, Head, Open, Tail, Window
from journalist.census import ChannelCount, JournalCensus, SetChannels, SetNoteCounts, StoreCount
from journalist.channel_lines import DAY_HOURS, HOUR_US, MINUTE_US, ChannelTallies, ChannelWalk, LineRanges, LineRuns, LinesSnapshot, compose_hour_levels, compose_status, merge_signals, read_line_number, unite_lines
from journalist.line_tally import ScopeTallies, count_fields
from journalist.load import CountLoad, FieldTally, FileCount, FileKey, PartChannels, list_journal_files
from journalist.ram_index import Budget, IndexState, RamIndex
from journalist.source import ALL_LINES, BUILT_IN_NAMES, DEFAULT_CHANNEL, DEFAULT_LINES, NOISE_LEVEL, PRIORITY_NAMES, UNSORTED, ChannelMatcher, JournalSource, LevelMatcher, Marker
from journalist.test_threads import _Ninja, _Receiver, _unlink
from journalist.view_md import read_view_window
from journalist.view_url import from_query_string, rule_from_query_string


def _lines(numbers, sequence: str = "s") -> LineRanges:
    runs = LineRuns()
    for number in numbers:
        runs.add_line(sequence, number)
    return runs.compose_ranges()


def _numbers(lines: LineRanges) -> set[int]:
    return {number for _, start, end in lines for number in range(start, end + 1)}


def test_the_ranges_do_what_sets_do():
    rng = random.Random(7)
    for _ in range(300):
        a = {rng.randrange(1, 60) for _ in range(rng.randrange(50))}
        b = {rng.randrange(1, 60) for _ in range(rng.randrange(50))}
        one, two = _lines(sorted(a, reverse=True)), _lines(b)
        assert _numbers(one) == a and one.count_lines() == len(a)
        assert _numbers(one.intersect_lines(two)) == a & b
        assert _numbers(one.subtract_lines(two)) == a - b
        assert _numbers(unite_lines((one, two))) == a | b
        assert all(one.has_line("s", n) == (n in a) for n in range(62))
        added = one.copy_ranges()
        assert [added.add_line("s", n) for n in b] == [n not in a for n in b]
        assert list(added) == list(unite_lines((one, two))), "added one by one, the same ranges"
        assert _numbers(one) == a, "the copy is its own"
        apart = list(added)
        assert all(before[2] + 1 < after[1] for before, after in zip(apart, apart[1:]))


def test_two_sequences_never_mix():
    a, b = _lines([1, 2, 3], "a"), _lines([2, 3, 4], "b")
    assert a.intersect_lines(b).count_lines() == 0
    assert a.subtract_lines(b).count_lines() == 3
    assert unite_lines((a, b)).count_lines() == 6


def test_a_line_only_observers_match_has_count_by_them_and_stays_unsorted():
    tallies = ChannelTallies((
        replace(DEFAULT_CHANNEL, id=1, visit_us=1, rules=(rule_from_query_string("prio=err"),)),
        replace(DEFAULT_CHANNEL, id=2, mark_sorted=True, rules=(rule_from_query_string("q=disk"),)),
    ), LinesSnapshot())
    tallies.count_line({"MESSAGE": b"net down", "PRIORITY": b"3"}, "s", 1, 1)
    tallies.count_line({"MESSAGE": b"disk down", "PRIORITY": b"3"}, "s", 2, 2)
    tallies.count_line({"MESSAGE": b"hello", "PRIORITY": b"6"}, "s", 3, 3)
    tallies.count_line({"MESSAGE": b"hello", "PRIORITY": b"6"}, "s", 3, 3)
    assert {number: tally.total for number, tally in tallies.by_channel.items()} == {ALL_LINES: 3, 1: 2, 2: 1, UNSORTED: 2, DEFAULT_LINES: 3}, (
        "a channel that sorts is no noise: Default keeps its lines")
    assert tallies.by_channel[1].new == 1 and tallies.by_channel[1].last_us == 2


JOURNAL_REMOTE = "/usr/lib/systemd/systemd-journal-remote"


@pytest.fixture
def journal_dir(tmp_path, monkeypatch):
    """A file a sequence: errors and warnings, notices, the rest; as a journal of their own."""
    if not os.path.exists(JOURNAL_REMOTE):
        pytest.skip(f"no {JOURNAL_REMOTE} to write a journal with")
    folder = tmp_path / "journal" / "machine"
    folder.mkdir(parents=True)
    for name, priorities, count in (("a", "err..warning", 900), ("b", "notice..notice", 900), ("c", "info..info", 1800)):
        export = tmp_path / f"{name}.export"
        with open(export, "wb") as file:
            subprocess.run(["journalctl", "-o", "export", "-p", priorities, "-n", str(count)], stdout=file, check=True)
        subprocess.run([JOURNAL_REMOTE, "-o", str(folder / f"{name}.journal"), str(export)], capture_output=True, check=True)
    monkeypatch.setattr(load_module, "JOURNAL_DIRS", (str(tmp_path / "journal"),))

    def open_reader(flags=None, files=None):
        return journal.Reader(files=files) if files is not None else journal.Reader(path=str(folder))

    copied_journal = SimpleNamespace(**{**vars(journal), "Reader": open_reader})
    for module in (census_module, channels_module, load_module, source_module, view_md_module):
        monkeypatch.setattr(module, "journal", copied_journal)
    return folder


def _walk_plainly() -> list[tuple[str, dict]]:
    reader = journal.Reader(files=list_journal_files())
    lines = []
    while reader._next():
        lines.append((reader._get_cursor(), reader._get_all()))
    reader.close()
    return lines


def _wait_for(condition, what: str) -> None:
    deadline = time.monotonic() + 40
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.02)


def _whole_channels(channels_db) -> set[int]:
    """A total alone may be the old rules' own: two rules can match as many lines."""
    with channels_db.reading() as db:
        return db.list_whole_channels()


def _has_counts(census: JournalCensus, ids: set[int]) -> bool:
    channels = census.counts.channels
    return set(channels) == {*BUILT_IN_NAMES, *ids} and all(type(count) is ChannelCount for count in channels.values())


@pytest.fixture
def census_label():
    label = "test-channel-lines"
    yield label
    if os.path.exists("/dev/mqueue" + ipc.thread_queue(label)):
        mqueue.unlink_message_queue(ipc.thread_queue(label))


def _add_channels(channels_db) -> tuple[int, ...]:
    """The most frequent identifier, marking sorted; a text, observing; a mix of both, marking, noise."""
    idents = Counter(str(fields.get("SYSLOG_IDENTIFIER", b""), "utf-8") for _, fields in _walk_plainly()
                     if type(fields.get("SYSLOG_IDENTIFIER", b"")) is bytes)
    (first, _), (second, _), *_ = idents.most_common()
    with channels_db.writing() as db:
        one = db.add_channel(channels_module.ChannelSettings("ident", "top-priority", "all", "", "", "yes"), (rule_from_query_string(f"pick=ident%3A{first}"),))
        two = db.add_channel(channels_module.ChannelSettings("text", "noise", "all", "", ""), (rule_from_query_string("q=e"),))
        three = db.add_channel(channels_module.ChannelSettings("mix", "noise", "all", "", "", "yes"), (rule_from_query_string("q=fail"),))
        db.add_rule(three, rule_from_query_string(f"pick=ident%3A{second}"))
    return one, two, three


def _expected(channels_db, lines) -> dict[int, set]:
    with channels_db.reading() as db:
        channels = db.read_channels()
    matcher, marks = ChannelMatcher(channels), {channel.id for channel in channels if channel.mark_sorted}
    noise = {channel.id for channel in channels if channel.level == NOISE_LEVEL}
    sets = {number: set() for number in (*BUILT_IN_NAMES, *(channel.id for channel in channels))}
    for cursor, fields in lines:
        ids = matcher.list_line_channels(fields)
        for number in (ALL_LINES, *ids, *(() if ids & marks else (UNSORTED,)), *(() if ids & noise else (DEFAULT_LINES,))):
            sets[number].add(read_line_number(cursor))
    return sets


def _stored(channels_db) -> dict[int, set]:
    with channels_db.reading() as db:
        rows = db.execute("SELECT channel, seqnum_id, line_start, line_end FROM channel_lines JOIN sequences ON sequences.id = sequence").fetchall()
    sets: dict[int, set] = {}
    for channel_id, sequence, start, end in rows:
        numbers = {(sequence, number) for number in range(start, end + 1)}
        assert not numbers & sets.setdefault(channel_id, set()), "a channel's ranges overlap"
        sets[channel_id] |= numbers
    return sets


def test_the_store_is_what_a_plain_walk_finds_and_a_second_start_runs_no_rule(journal_dir, channels_db, census_label, monkeypatch):
    ids = _add_channels(channels_db)
    expected = _expected(channels_db, _walk_plainly())
    assert all(expected[number] for number in ids)
    assert expected[UNSORTED] < expected[ALL_LINES] and expected[DEFAULT_LINES] < expected[ALL_LINES]
    assert expected[UNSORTED] - expected[DEFAULT_LINES], "a noise channel that only observes: hidden from Default, still unsorted"
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {*ids}), "counted")
        first = census.counts.channels
    assert {number: count.total for number, count in first.items()} == {number: len(expected[number]) for number in first}
    assert _stored(channels_db) == {number: expected[number] for number in (ALL_LINES, *ids)}

    tried = []
    plain = ChannelMatcher.list_line_channels
    monkeypatch.setattr(ChannelMatcher, "list_line_channels", lambda self, raw: tried.append(1) or plain(self, raw))
    again = JournalCensus(label=census_label, channels_db=channels_db)
    with again as census:
        _wait_for(lambda: census.counts.channels, "the stored counts shown")
        if type(census.counts.channels[ids[0]]) is StoreCount:
            assert census.counts.channels[ids[0]].total == len(expected[ids[0]])
        _wait_for(lambda: _has_counts(census, {*ids}), "counted again")
        assert census.counts.channels == first
    assert not tried, "every line was checked by the run before"


def test_a_new_rule_finds_its_channel_anew_and_leaves_the_others(journal_dir, channels_db, census_label):
    one, two, three = _add_channels(channels_db)
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {one, two, three}), "counted")
        with channels_db.writing() as db:
            db.add_rule(two, rule_from_query_string("prio=warning"))
            assert two not in db.list_whole_channels()
            census.post(census.thread_state, SetChannels(db.read_channels()))
        expected = _expected(channels_db, _walk_plainly())
        _wait_for(lambda: two in _whole_channels(channels_db), "read whole by the new rule")
        _wait_for(lambda: census.counts.channels[two].total == len(expected[two]), "the new rule counted")
        assert _stored(channels_db) == {number: expected[number] for number in (ALL_LINES, one, two, three)}


def test_a_moved_channel_is_published_before_its_recount_ends(journal_dir, channels_db, census_label, monkeypatch):
    ids = _, two, _ = _add_channels(channels_db)
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {*ids}), "counted")
        monkeypatch.setattr(census_module.CountLoad, "start", lambda self: self)  # a recount that never ends
        with channels_db.writing() as db:
            db.move_channel(two, "low-priority")
            census.post(census.thread_state, SetChannels(db.read_channels()))
        _wait_for(lambda: {channel.id: channel.level for channel in census.counts.channel_list}[two] == "low-priority", "published")


def test_the_note_counts_are_read_at_the_start_and_published_after_a_write(journal_dir, channels_db, census_label):
    ids = one, two, _ = _add_channels(channels_db)
    writer = channels_module.NoteWriter("oleg", "stem", "opus", "s-1", "10.0.0.1")
    with channels_db.writing() as db:
        db.add_note(one, "t", "b", writer)
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {*ids}), "counted")
        assert census.counts.note_counts == {one: 1}
        with channels_db.writing() as db:
            db.add_note(two, "t", "b", writer)
            census.post(census.thread_state, SetNoteCounts(db.count_notes(), db.count_waiting_notes()))
        _wait_for(lambda: census.counts.note_counts == {one: 1, two: 1}, "published with no new line")


@pytest.mark.parametrize("is_running", [True, False])
def test_the_lines_of_a_file_journald_dropped_are_evicted(journal_dir, channels_db, census_label, is_running):
    ids = _add_channels(channels_db)
    gone = sorted(journal_dir.iterdir())[1]

    def check_eviction(census):
        expected = _expected(channels_db, _walk_plainly())
        _wait_for(lambda: _has_counts(census, {*ids}) and
                  census.counts.channels[UNSORTED].total == len(expected[UNSORTED]), "walked again")
        ranges = _stored(channels_db)  # no row for a channel left with no line
        assert {number: ranges.get(number, set()) for number in (ALL_LINES, *ids)} == {number: expected[number] for number in (ALL_LINES, *ids)}
        assert {number: census.counts.channels[number].total for number in ids} == {number: len(expected[number]) for number in ids}

    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {*ids}), "counted")
        before = len(_stored(channels_db)[ALL_LINES])
        gone.unlink()
        if is_running:  # the directory's own notice, as of journald's vacuum
            check_eviction(census)
    if not is_running:
        with JournalCensus(label=census_label, channels_db=channels_db) as census:
            check_eviction(census)
    assert len(_stored(channels_db)[ALL_LINES]) < before


def test_appended_lines_are_stored_as_the_whole_would_be(channels_db):
    """The follower's store, a batch at a time, a number missing here and there."""
    with channels_db.writing() as db:
        db.add_channel(channels_module.ChannelSettings("disk", "noise", "all", "", ""), (rule_from_query_string("q=disk"),))
        channels = db.read_channels()
    rng = random.Random(3)
    tallies = ChannelTallies(channels, LinesSnapshot())
    with channels_db.writing() as db:
        db.store_walk(tallies)
    number = 0
    for _ in range(30):
        for _ in range(rng.randrange(1, 40)):
            number += rng.choice((1, 1, 1, 1, 5))
            tallies.count_line({"MESSAGE": rng.choice((b"disk", b"disk", b"net"))}, rng.choice("ab"), number, number)
        with channels_db.writing() as db:
            db.store_appended_lines(tallies)
        tallies.clear_unstored()
        with channels_db.reading() as db:
            snapshot = db.read_snapshot()
        assert sorted(snapshot.all_lines) == sorted(tallies.by_channel[ALL_LINES].lines)
        assert sorted(snapshot.by_channel[1].lines) == sorted(tallies.by_channel[1].lines)


def test_a_range_the_journal_cuts_is_stored_cut(channels_db):
    def store_lines(numbers):
        lines = LinesSnapshot(_lines(numbers))
        with channels_db.writing() as db:
            gone = db.store_walk(ChannelTallies((), lines))
        with channels_db.reading() as db:
            return gone, list(db.read_snapshot().all_lines), db.execute("SELECT count(*) FROM sequences").fetchone()[0]

    assert store_lines(range(1, 21)) == (0, [("s", 1, 20)], 1)
    assert store_lines([*range(5, 9), *range(12, 21)]) == (1, [("s", 5, 8), ("s", 12, 20)], 1)
    assert store_lines(range(12, 21)) == (1, [("s", 12, 20)], 1)
    assert store_lines(()) == (1, [], 0)


def test_channels_and_the_built_in_ones_read_through_the_ranges_are_what_the_scan_reads(journal_dir, channels_db, census_label):
    ids = _add_channels(channels_db)
    lines = _walk_plainly()
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {*ids}), "counted")

    def read_channel(number):
        with channels_db.reading() as db:
            return db.read_channel(number)

    middle = lines[len(lines) // 2][0]
    for name in ("unsorted", "default", "all", *map(str, ids)):
        for start in ("", f"c:{middle}"):
            for narrowed in ("", "&prio=notice", "&level=debug", "&level=debug&level=err", "&pick=ident%3Akernel"):
                query, _ = from_query_string(f"channel={name}&boot=all{narrowed}", read_channel)
                by_ranges = read_view_window(None, query, start, (), channels_db)
                by_scan = read_view_window(None, query, start, ())
                assert by_ranges.lines == by_scan.lines, (name, start, narrowed)
                assert (by_ranges.at_head, by_ranges.at_end) == (by_scan.at_head, by_scan.at_end)


def test_a_jump_is_made_only_after_a_run_of_lines_outside_the_channel(journal_dir, channels_db, census_label):
    """A jump is a look into the store and a seek into every journal file."""
    ids = _add_channels(channels_db)
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {*ids}), "counted")
    with channels_db.reading() as db:
        unsorted = db.read_channel(UNSORTED)
    query, _ = from_query_string("channel=unsorted&level=debug", lambda number: unsorted)
    inside = len(_expected(channels_db, _walk_plainly())[UNSORTED])
    reader = view_md_module.journal.Reader(source_module.MERGE_FLAGS)
    source_module.apply_query(reader, query)
    line_jumps = channels_db.open_line_jumps(unsorted)
    meter = source_module.ScanMeter(None, line_jumps)
    for _ in source_module.read_window(reader, Tail(query, 1_000_000), meter):
        pass
    line_jumps.close()
    reader.close()
    assert inside > 100, "the journal copied has too few lines to tell"
    assert meter.lines >= inside
    assert meter.jumps * source_module.JUMP_AFTER_LINES <= meter.lines - inside


def test_the_page_reads_unsorted_through_the_ranges_and_drops_them_when_a_rule_resets(journal_dir, channels_db, census_label):
    """The source thread's view: a window by the ranges, the next one by the rules."""
    one, two, three = _add_channels(channels_db)
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {one, two, three}), "counted")
    with channels_db.reading() as db:
        unsorted = db.read_channel(UNSORTED)
    query, _ = from_query_string("channel=unsorted", lambda number: unsorted)
    expected = read_view_window(None, query, "", ()).lines[-50:]
    ninja = _Ninja()
    labels = ("test-lines-receiver", "test-lines-source")
    with _Receiver(labels[0]) as receiver, JournalSource(label=labels[1], channels_db=channels_db) as source:
        source.post(ninja, Open(receiver))
        source.post(ninja, Head(query, 50))
        head = ninja.next_of(Window)
        source.post(ninja, Tail(query, 50))
        assert ninja.next_of(Window).lines == expected
        assert source.views[ninja].meter.line_jumps is not None

        with channels_db.writing() as db:
            db.add_rule(three, rule_from_query_string("q=no+such+line"))
        source.post(ninja, Head(query, 50))
        assert ninja.next_of(Window) == head
        assert source.views[ninja].meter.line_jumps is None, "a channel it needs is not whole"
        source.post(ninja, Close())
    _unlink(*labels)


def test_a_channel_not_whole_has_no_jumps(channels_db):
    with channels_db.writing() as db:
        db.add_channel(channels_module.ChannelSettings("disk", "noise", "all", "", "", "yes"), (rule_from_query_string("q=disk"),))
    with channels_db.reading() as db:
        [channel], unsorted = db.read_channels(), db.read_channel(UNSORTED)
    assert channels_db.open_line_jumps(channel) is None
    assert channels_db.open_line_jumps(unsorted) is None


def test_a_walk_leaves_the_followers_lines_to_the_follower(journal_dir):
    """A line past the follower's last number of its sequence is not the walk's."""
    lines = _walk_plainly()
    sequence, number = read_line_number(lines[len(lines) // 2][0])
    walk = ChannelWalk((), LinesSnapshot(), {sequence: number}, time.time_ns() // 1000)
    now = time.time_ns() // 1000
    parts = []
    CountLoad(dict.fromkeys(list_journal_files(), now), now, parts.append, walk, {}).start().join()
    met = unite_lines(part.channels[ALL_LINES].lines for part in parts)
    expected = {read_line_number(cursor) for cursor, _ in lines}
    assert met.count_lines() == len({(s, n) for s, n in expected if s != sequence or n <= number})


def test_line_jumps_leave_no_connection_for_the_process_end(channels_db):
    channel = replace(DEFAULT_CHANNEL, exclude_rules=(rule_from_query_string("q=disk"),))
    assert channels_db.open_line_jumps(channel) is None, "nothing read yet"
    release_all_databases()

    with channels_db.writing() as db:
        db.execute("INSERT INTO sequences (seqnum_id) VALUES ('a')")
        db.execute("INSERT INTO channel_lines VALUES (0, 1, 1, 1)")
    channels_db.open_line_jumps(channel).close()
    release_all_databases()


def test_the_status_is_the_worst_of_the_day_and_a_good_line_ends_the_alarms_before_it():
    now = 100 * 24 * HOUR_US
    ago = lambda hours: now - hours * HOUR_US  # noqa: E731
    for signals, status in (
        ({}, ""),
        ({"info": ago(1)}, "info"),
        ({"info": ago(1), "warning": ago(5)}, "warning"),
        ({"info": ago(1), "warning": ago(2), "err": ago(20)}, "err"),
        ({"info": ago(1), "crit": ago(DAY_HOURS + 1)}, "info"),
        ({"err": ago(3), "good": ago(2)}, "good"),
        ({"err": ago(3), "good": ago(2), "info": ago(1)}, "good"),
        ({"err": ago(1), "good": ago(2)}, "err"),
        ({"err": ago(3), "good": ago(2), "warning": ago(1)}, "warning"),
        ({"notice": ago(1), "good": ago(DAY_HOURS + 1)}, "notice"),
    ):
        assert compose_status({(us // HOUR_US, level): us for level, us in signals.items()}, now) == status, signals


def test_each_hour_keeps_its_own_level_after_the_channel_turned_good():
    hour = 1000
    at = lambda ago, minute: ((hour - ago) * 60 + minute) * HOUR_US // 60  # noqa: E731
    now = at(0, 59)
    for lines, last_hours in (
        ((), ["", "", "", ""]),
        ((("info", at(2, 0)),), ["", "", "", ""]),
        ((("err", at(3, 0)), ("good", at(0, 5))), ["err", "err", "err", "good"]),
        ((("err", at(3, 0)), ("err", at(1, 0)), ("good", at(1, 5))), ["err", "err", "err", "good"]),
        ((("good", at(3, 0)), ("err", at(1, 5))), ["good", "good", "err", "err"]),
        ((("err", at(3, 0)), ("warning", at(2, 0))), ["err", "err", "err", "err"]),
        ((("err", at(3, 0)), ("good", at(2, 5)), ("warning", at(2, 9))), ["err", "warning", "warning", "warning"]),
        ((("good", at(3, 0)), ("warning", at(2, 5)), ("err", at(2, 9)), ("good", at(2, 30))), ["good", "err", "good", "good"]),
    ):
        signals = {(us // HOUR_US, level): us for level, us in lines}
        hour_levels = compose_hour_levels(signals, now)
        assert len(hour_levels) == DAY_HOURS and list(hour_levels[-4:]) == last_hours, lines
        assert set(hour_levels[:-4]) == {""}


def _marker(level: str, params: str) -> Marker:
    return Marker(level, rule_from_query_string(params))


def test_the_first_marker_that_matches_gives_the_level_else_the_priority():
    levels = LevelMatcher((
        replace(DEFAULT_CHANNEL, id=1, markers=(_marker("info", "q=harmless"), _marker("err", "q=failed"), _marker("good", "q=done&prio=info"))),
        replace(DEFAULT_CHANNEL, id=2),
    ))
    for message, priority, level in ((b"it failed", b"6", "err"), (b"harmless: failed", b"3", "info"), (b"done", b"6", "good"), (b"done", b"7", "debug"), (b"x", b"4", "warning")):
        raw = {"MESSAGE": message, "PRIORITY": priority}
        assert levels.read_line_level(1, raw) == level
    assert levels.read_line_level(2, {"MESSAGE": b"it failed", "PRIORITY": b"6"}) == "info", "another channel's markers are not its"


def test_the_census_reads_the_status_from_the_files_the_store_and_new_markers(journal_dir, channels_db, census_label, monkeypatch):
    """The copied lines made a day's: all of them count."""
    monkeypatch.setattr(channel_lines_module, "DAY_HOURS", 24 * 3650)
    one, two, three = _add_channels(channels_db)
    lines = _walk_plainly()

    def expect_status(number):
        with channels_db.reading() as db:
            channels = db.read_channels()
        matcher, levels, signals = ChannelMatcher(channels), LevelMatcher(channels), {}
        for cursor, fields in lines:
            if number in matcher.list_line_channels(fields):
                us = int(cursor[cursor.index(";t=") + 3:].split(";")[0], 16)
                merge_signals(signals, {(us // HOUR_US, levels.read_line_level(number, fields)): us})
        return compose_status(signals, time.time_ns() // 1000)

    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {one, two, three}), "counted")
        assert {number: census.counts.channels[number].status for number in (one, two, three)} == {number: expect_status(number) for number in (one, two, three)}
        assert census.counts.channels[two].status == "err" or census.counts.channels[two].status in ("emerg", "alert", "crit")
        assert census.counts.channels[ALL_LINES].status == "", "a built-in one has none"

        with channels_db.writing() as db:
            db.add_marker(two, _marker("info", "q=e"))
            assert two in db.list_whole_channels(), "its lines are the same"
            census.post(census.thread_state, SetChannels(db.read_channels()))
        assert expect_status(two) == "info"
        _wait_for(lambda: census.counts.channels[two].status == "info", "every line quieted by the marker")

    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {one, two, three}), "counted out of the store")
        assert {number: census.counts.channels[number].status for number in (one, two, three)} == {number: expect_status(number) for number in (one, two, three)}


def test_an_appended_line_changes_the_status():
    tallies = ChannelTallies((replace(DEFAULT_CHANNEL, id=1, rules=(rule_from_query_string("q=sync"),),
                                      markers=(_marker("err", "q=failed"), _marker("good", "q=finished"))),), LinesSnapshot())
    now = time.time_ns() // 1000
    for number, (message, status) in enumerate(((b"sync on", "info"), (b"sync failed", "err"), (b"sync on", "err"), (b"sync finished", "good"), (b"sync on", "good"))):
        tallies.count_line({"MESSAGE": message, "PRIORITY": b"6"}, "s", number, now + number)
        assert compose_status(tallies.by_channel[1].signals, now + 10) == status


def test_a_channels_filters_count_its_lines_by_the_level_they_have_in_it(journal_dir, channels_db, census_label):
    """Against a plain walk: after the first count, and after new markers."""
    one, two, three = _add_channels(channels_db)
    lines = _walk_plainly()

    def expect_counts():
        with channels_db.reading() as db:
            channels = db.read_channels()
        matcher, levels = ChannelMatcher(channels), LevelMatcher(channels)
        noise = {channel.id for channel in channels if channel.level == NOISE_LEVEL}
        counts = {number: Counter() for number in (one, two, three, ALL_LINES, DEFAULT_LINES)}
        for _, fields in lines:
            own, ids = int(fields.get("PRIORITY", b"7")), matcher.list_line_channels(fields)
            for number in ids:
                level = levels.read_line_level(number, fields)
                counts[number][own if level == "good" else PRIORITY_NAMES.index(level)] += 1
            counts[ALL_LINES][own] += 1
            counts[DEFAULT_LINES][own] += not ids & noise
        return {number: +count for number, count in counts.items()}

    def read_counts(census):
        counts = {}
        for number in (one, two, three, ALL_LINES, DEFAULT_LINES):
            counts[number] = Counter()
            for priority, tally in census.counts.scopes[number]:
                counts[number][priority] += sum(n for (_, _, field, _), n in tally.items() if field == "")
        return counts

    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {one, two, three}), "counted")
        assert read_counts(census) == expect_counts()
        with channels_db.writing() as db:
            db.add_marker(two, _marker("crit", "q=er"))
            db.add_marker(two, _marker("good", "q=st"))
            census.post(census.thread_state, SetChannels(db.read_channels()))
        expected = expect_counts()
        assert expected[two][2] > 0
        _wait_for(lambda: read_counts(census) == expected, "counted by the new markers")


def test_prio_in_a_channel_shows_the_lines_its_markers_raise_the_same_through_the_ram_index(journal_dir, channels_db, census_label):
    one, two, three = _add_channels(channels_db)
    with channels_db.writing() as db:
        db.add_marker(two, _marker("debug", "q=error"))
        db.add_marker(two, _marker("err", "q=session"))
        db.add_marker(two, _marker("good", "q=start"))
        db.add_marker(one, _marker("info", "q=e"))
    with channels_db.reading() as db:
        channels = {channel.id: channel for channel in db.read_channels()}
    lines = _walk_plainly()
    index = RamIndex(Budget(1 << 28, "test"))
    with JournalCensus(label=census_label, index=index, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {one, two, three}) and index.state is IndexState.WHOLE, "counted")
        for number, param in ((two, "prio=err"), (two, "prio=warning"), (two, "prio=debug"), (one, "prio=err"), (one, "prio=warning"),
                              (two, "level=err"), (two, "level=debug"), (one, "level=info"), (one, "level=err&level=notice")):
            query, _ = from_query_string(f"channel={number}&boot=all&{param}", channels.get)
            matcher, levels = ChannelMatcher((channels[number],)), LevelMatcher((channels[number],))
            expected = {}
            for cursor, fields in lines:
                if not matcher.list_line_channels(fields):
                    continue
                level, own = levels.read_line_level(number, fields), int(fields.get("PRIORITY", b"7"))
                priority = own if level == "good" else PRIORITY_NAMES.index(level)
                if priority in query.priorities:
                    expected[cursor] = priority
            for start in ("", f"c:{lines[len(lines) // 2][0]}"):
                scan, by_ram = (read_view_window(each, query, start, ()) for each in (None, index))
                assert scan.lines == by_ram.lines, (number, param, start)
                assert len(scan.lines) == min(len(expected), 1000), (number, param, start)
                shown = {line.cursor: int(line.attrs["prio"]) for line in scan.lines}
                assert shown.keys() <= expected.keys()
                assert param == "prio=debug" or all(expected[cursor] == priority for cursor, priority in shown.items()), (number, param)


def _read_us(cursor: str) -> int:
    return int(cursor[cursor.index(";t=") + 3:].split(";")[0], 16)


def _append_lines(tmp_path, file, count: int) -> None:
    """This boot's lines given the time now, as journald appends: at the file's end, by the next
    numbers of its sequence."""
    export = tmp_path / "more.export"
    text = subprocess.run(["journalctl", "-o", "export", "-b", "-n", str(count)], capture_output=True, check=True).stdout
    for name, now_us in ((b"__REALTIME_TIMESTAMP", time.time_ns() // 1000), (b"__MONOTONIC_TIMESTAMP", time.monotonic_ns() // 1000)):
        text = re.sub(rb"(?m)^" + name + rb"=\d+$", name + b"=%d" % now_us, text)
    export.write_bytes(text)
    subprocess.run([JOURNAL_REMOTE, "-o", str(file), str(export)], capture_output=True, check=True)


def _count_plainly() -> tuple[Counter, Counter]:
    tally, names = Counter(), Counter()
    for _, fields in _walk_plainly():
        count_fields(fields, tally)
        names.update(fields.keys())
    return tally, names


def _is_right(census: JournalCensus, ids) -> bool:
    tally, names = _count_plainly()
    fields = {name: count.lines for name, count in census.counts.fields.items()}
    return _has_counts(census, {*ids}) and census.counts.tally == tally and fields == names


def _whole_files(channels_db) -> dict[FileKey, int]:
    with channels_db.reading() as db:
        return db.read_counted_lines()


@pytest.fixture
def lines_read(monkeypatch):
    """Each line a worker counts."""
    lines, plain = [], PartChannels.count_line
    monkeypatch.setattr(PartChannels, "count_line", lambda self, *line: lines.append(line[:2]) or plain(self, *line))
    return lines


def test_a_second_start_reads_the_lines_since_the_first_alone(journal_dir, channels_db, census_label, tmp_path, lines_read):
    ids = _add_channels(channels_db)
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {*ids}), "counted")
        assert _is_right(census, ids)
    before = _walk_plainly()
    assert len(lines_read) == len(before) and len(_whole_files(channels_db)) == 3
    lines_read.clear()

    _append_lines(tmp_path, journal_dir / "c.journal", 40)
    appended = {read_line_number(cursor) for cursor, _ in _walk_plainly()} - {read_line_number(cursor) for cursor, _ in before}
    assert appended
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {*ids}), "counted again")
        assert _is_right(census, ids)
        expected = _expected(channels_db, _walk_plainly())
        assert {number: count.total for number, count in census.counts.channels.items()} == {number: len(expected[number]) for number in expected}
    assert set(lines_read) == appended and len(lines_read) == len(appended)
    assert _stored(channels_db) == {number: expected[number] for number in (ALL_LINES, *ids)}


@pytest.mark.parametrize("is_running", [True, False])
def test_a_file_journald_dropped_leaves_every_count(journal_dir, channels_db, census_label, lines_read, is_running):
    ids = _add_channels(channels_db)
    gone = journal_dir / "b.journal"
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {*ids}), "counted")
        lines_read.clear()
        gone.unlink()
        if is_running:
            _wait_for(lambda: _is_right(census, ids), "the file's lines taken out")
            assert census.counts.channels[ALL_LINES].new == len(_walk_plainly())
    if not is_running:
        with JournalCensus(label=census_label, channels_db=channels_db) as census:
            _wait_for(lambda: _has_counts(census, {*ids}), "counted")
            assert _is_right(census, ids)
    assert not lines_read, "no file read again"
    assert len(_whole_files(channels_db)) == 2


def test_a_rotated_file_is_counted_to_its_end_for_the_store(journal_dir, channels_db, census_label, tmp_path, lines_read):
    ids = _add_channels(channels_db)
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {*ids}), "counted")
        lines_read.clear()
        _append_lines(tmp_path, journal_dir / "c.journal", 40)
        _wait_for(lambda: _is_right(census, ids), "followed")
        assert not lines_read, "the follower's"
        os.rename(journal_dir / "c.journal", journal_dir / "c@1-2-3.journal")
        _append_lines(tmp_path, journal_dir / "d.journal", 5)
        lasts = {}
        for cursor, _ in _walk_plainly():
            sequence, number = read_line_number(cursor)
            lasts[sequence] = max(number, lasts.get(sequence, 0))
        _wait_for(lambda: lines_read, "the rotated file's end read")
        sequence = lines_read[0][0]
        _wait_for(lambda: lasts[sequence] in _whole_files(channels_db).values(), "stored")
        _wait_for(lambda: _is_right(census, ids), "counted once")
    lines_read.clear()
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {*ids}), "counted again")
        assert _is_right(census, ids)
    assert sequence not in {each for each, _ in lines_read}


def test_a_line_in_the_store_that_no_file_has_makes_the_start_read_every_file(journal_dir, channels_db, census_label, lines_read):
    ids = _add_channels(channels_db)
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {*ids}), "counted")
    lines_read.clear()
    with channels_db.writing() as db:
        db.execute("INSERT INTO channel_lines (channel, sequence, line_start, line_end) SELECT 0, id, 99999990, 99999999 FROM sequences LIMIT 1")
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _wait_for(lambda: _has_counts(census, {*ids}), "counted")
        assert _is_right(census, ids)
        assert census.counts.channels[ALL_LINES].total == len(_walk_plainly()) == len(lines_read)


def test_the_new_lines_and_the_hours_are_those_after_the_visit(journal_dir, channels_db, census_label, monkeypatch):
    monkeypatch.setattr(channel_lines_module, "DAY_HOURS", 24 * 3650)
    ids = _, two, _ = _add_channels(channels_db)
    times = {read_line_number(cursor): _read_us(cursor) for cursor, _ in _walk_plainly()}
    expected = _expected(channels_db, _walk_plainly())[two]
    visit_us = sorted(times[line] for line in expected)[len(expected) // 2]
    with channels_db.writing() as db:
        db.execute("UPDATE channels SET visit_us = ? WHERE id = ?", (visit_us, two))
    for start in ("from the files", "from the store"):
        with JournalCensus(label=census_label, channels_db=channels_db) as census:
            _wait_for(lambda: _has_counts(census, {*ids}), start)
            count = census.counts.channels[two]
            assert count.new == sum(times[line] > visit_us for line in expected), start
            assert sum(count.day) == count.day_lines == len(expected), start


def test_the_day_is_the_last_24_hours_not_the_clock_hours_of_the_squares():
    now_us = 500_000 * HOUR_US + 5 * MINUTE_US  # 5 minutes past the hour
    ages = {"23 h 30 min": 1410, "24 h": 1440, "24 h 1 min": 1441, "10 min": 10}
    for source in ("the follower", "the minutes"):
        tallies = ChannelTallies((), LinesSnapshot())
        for number, minutes in enumerate(ages.values(), 1):
            tallies.count_line({"MESSAGE": b"x"}, "s", number, now_us - minutes * MINUTE_US)
        if source == "the minutes":
            tallies.count_recent_lines(now_us, {})
        tally = tallies.by_channel[ALL_LINES]
        assert tally.count_day_lines(now_us) == 3, source
        hour_lines = tally.list_hour_lines(now_us)
        assert len(hour_lines) == DAY_HOURS and sum(hour_lines) == hour_lines[-2] == 1, source
        assert tally.count_day_lines(now_us + 30 * MINUTE_US) == 2, f"{source}: the window moves with no recount"


def test_lines_evicted_leave_the_ranges_as_sets_do_here_and_in_the_store(channels_db):
    rng = random.Random(5)
    with channels_db.writing() as db:
        db.add_channel(channels_module.ChannelSettings("disk", "noise", "all", "", ""), (rule_from_query_string("q=disk"),))
        channels = db.read_channels()
    for _ in range(60):
        numbers = {n for n in range(1, 80) if rng.random() < 0.8}
        disk = {n for n in numbers if rng.random() < 0.5}
        tallies = ChannelTallies(channels, LinesSnapshot())
        for n in sorted(numbers):
            tallies.count_line({"MESSAGE": b"disk" if n in disk else b"net"}, "s", n, n)
        with channels_db.writing() as db:
            db.store_walk(tallies)
        first, last = sorted(rng.sample(sorted(numbers), 2))
        gone = {n for n in numbers if first <= n <= last and rng.random() < 0.6}
        for _ in tallies.evict_lines(_lines(sorted(gone))):
            pass
        with channels_db.writing() as db:
            db.store_line_ranges(tallies, "s", last)
        with channels_db.reading() as db:
            snapshot = db.read_snapshot()
        assert _numbers(snapshot.all_lines) == numbers - gone == _numbers(tallies.by_channel[ALL_LINES].lines)
        assert _numbers(snapshot.by_channel[1].lines) == disk - gone


def _file_count(first: int, counted_to: int, numbers, prio: bytes = b"3") -> FileCount:
    scopes, names = ScopeTallies(), FieldTally()
    for number in numbers:
        fields = {"PRIORITY": prio, "_BOOT_ID": b"b", "SYSLOG_IDENTIFIER": b"a"}
        scopes.count_line(frozenset({(ALL_LINES, int(prio))}), fields, number * 30_000_000)
        names.count_line(fields)
    return FileCount(FileKey("s", first), counted_to, max(numbers), scopes, names, {1: {(1, "err"): max(numbers)}})


def test_a_files_count_grows_by_its_later_lines_and_is_read_when_whole(channels_db):
    with channels_db.writing() as db:
        db.add_channel(channels_module.ChannelSettings("disk", "noise", "all", "", ""), (rule_from_query_string("q=disk"),))
        db.store_file_count(_file_count(1, 0, range(1, 11)))
        db.store_file_count(_file_count(50, 0, range(50, 53), b"6"))
        assert not db.read_counted_lines()
        db.mark_files_whole([FileKey("s", 1), FileKey("s", 50)], db.read_channels())
        db.store_file_count(_file_count(1, 10, range(11, 15)))
        assert db.read_counted_lines() == {FileKey("s", 50): 52}, "its new lines are not in channel_lines yet"
        db.mark_files_whole([FileKey("s", 1)], db.read_channels())
        scopes, names = db.read_file_counts(db.list_whole_files())
        assert scopes.count_lines() == 17 and names.lines["PRIORITY"] == 17
        assert scopes.compose_tally()[("b", 3, "SYSLOG_IDENTIFIER", "a")] == 14
        assert db.read_signals() == {1: {(1, "err"): 52}}

        gone = db.drop_files({FileKey("s", 50)})
        assert gone.files == ((FileKey("s", 1), 14),) and gone.scopes.count_lines() == 14
        scopes.subtract_tallies(gone.scopes)
        left, _ = db.read_file_counts(db.list_whole_files())
        assert scopes.compose_tally() == left.compose_tally()
        assert {scope: lines.minutes for scope, lines in scopes.by_scope.items()} == {scope: lines.minutes for scope, lines in left.by_scope.items()}


def test_only_a_change_of_how_lines_count_makes_the_files_be_read_anew(channels_db):
    settings = channels_module.ChannelSettings("disk", "noise", "all", "", "")
    rules = (rule_from_query_string("q=disk"),)
    with channels_db.writing() as db:
        number = db.add_channel(settings, rules)

        def is_whole_after(change) -> bool:
            db.store_file_count(_file_count(1, 0, range(1, 3)))
            db.mark_files_whole([FileKey("s", 1)], db.read_channels())
            change()
            return bool(db.read_counted_lines())

        assert is_whole_after(lambda: db.change_channel(number, replace(settings, title="disks", since="-1h"), rules, ()))
        assert is_whole_after(lambda: db.mark_channel_visit(number))
        assert is_whole_after(lambda: db.move_channel(number, "noise"))
        assert not is_whole_after(lambda: db.move_channel(number, "low-priority"))
        assert not is_whole_after(lambda: db.change_channel(number, replace(settings, mark_sorted="yes"), rules, ()))
        assert not is_whole_after(lambda: db.add_marker(number, _marker("info", "q=e")))
        assert not is_whole_after(lambda: db.add_rule(number, rule_from_query_string("q=net")))
        assert not is_whole_after(lambda: db.add_channel(replace(settings, title="other"), rules))


def test_a_files_values_come_back_from_the_store_as_they_were(channels_db):
    values = ["", "it's \"q\" \\ é 日本 🦊", "a\tb\nc", "nul \0 inside", "0042", "1e3"]
    count = _file_count(1, 0, range(1, 3))
    lines = count.scopes.by_scope[frozenset({(ALL_LINES, 3)})]
    lines.tally.update({("b", 3, "SYSLOG_IDENTIFIER", value): 7 for value in values})
    count.names.lines["X"], count.names.examples["X"] = 1, values[1]
    with channels_db.writing() as db:
        db.store_file_count(count)
        db.mark_files_whole([count.key], ())
        scopes, names = db.read_file_counts(db.list_whole_files())
    assert scopes.compose_tally() == count.scopes.compose_tally()
    assert names.examples["X"] == values[1]


def test_a_store_slower_to_read_than_a_threads_start_may_take_stops_no_start(journal_dir, channels_db, census_label, monkeypatch):
    ids = _add_channels(channels_db)
    plain = channels_module.ChannelsDBReading.read_snapshot
    monkeypatch.setattr(JournalCensus, "_READY_WAIT", 0.5)
    monkeypatch.setattr(channels_module.ChannelsDBReading, "read_snapshot", lambda self: time.sleep(1.2) or plain(self))
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        assert census.counts.progress == 0.0
        _wait_for(lambda: _has_counts(census, {*ids}), "counted")
        assert _is_right(census, ids)


def test_a_census_stopped_as_it_reads_its_store_ends_plainly(journal_dir, channels_db, census_label, monkeypatch):
    plain = channels_module.ChannelsDBReading.read_snapshot
    monkeypatch.setattr(channels_module.ChannelsDBReading, "read_snapshot", lambda self: time.sleep(0.5) or plain(self))
    with JournalCensus(label=census_label, channels_db=channels_db):
        pass


def _post_channels(census: JournalCensus, db) -> None:
    census.post(census.thread_state, SetChannels(db.read_channels(), db.read_archived_channels()))


def _list_later_files(archived_us: int) -> list[FileKey]:
    return [file.key for file in load_module.read_journal_files() if load_module.read_last_time(file.path) > archived_us]


def _check_counts(channels_db, census: JournalCensus, ids) -> None:
    """Every count a page shows, against the plain walk by the channels active now."""
    expected = _expected(channels_db, _walk_plainly())
    totals = {number: len(lines) for number, lines in expected.items()}
    _wait_for(  # published at most once a second
        lambda: _is_right(census, ids) and {number: count.total for number, count in census.counts.channels.items()} == totals,
        f"counted: {totals}"
    )
    counts = census.counts
    in_scopes = {
        number: sum(lines for _, tally in pairs for (_, _, field, _), lines in tally.items() if not field)
        for number, pairs in counts.scopes.items()
    }
    assert in_scopes == {number: len(lines) for number, lines in expected.items()}


def test_an_archived_channel_is_out_of_every_count_with_no_line_read_and_meets_no_rule(journal_dir, channels_db, census_label, lines_read, tmp_path):
    """The noise one that marks: its lines are Default's and Unsorted's again."""
    one, two, three = _add_channels(channels_db)
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _check_counts(channels_db, census, (one, two, three))
        lines_read.clear()
        with channels_db.writing() as db:
            db.archive_channel(three)
            _post_channels(census, db)
        _wait_for(lambda: _has_counts(census, {one, two}), "archived")
        _check_counts(channels_db, census, (one, two))
        assert [channel.id for channel in census.counts.archived] == [three]
        _append_lines(tmp_path, journal_dir / "c.journal", 40)
        _check_counts(channels_db, census, (one, two))
        assert not lines_read, "no file read"
        assert three not in {channel.id for channel in census.channel_count.shown.matcher.channels}
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _check_counts(channels_db, census, (one, two))


@pytest.mark.parametrize("is_running", [True, False])
def test_a_restored_channel_is_counted_on_from_its_archive_by_the_files_with_later_lines(
        journal_dir, channels_db, census_label, lines_read, tmp_path, is_running):
    ids = one, two, three = _add_channels(channels_db)
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _check_counts(channels_db, census, ids)
        with channels_db.writing() as db:
            db.archive_channel(three)
            _post_channels(census, db)
        _wait_for(lambda: _has_counts(census, {one, two}), "archived")
        _append_lines(tmp_path, journal_dir / "c.journal", 40)
        _check_counts(channels_db, census, (one, two))
        lines_read.clear()
        later = _list_later_files(census.counts.archived[0].archived_us)
        assert len(later) == 1, "c alone"
        if is_running:
            with channels_db.writing() as db:
                db.restore_channel(three, later)
                _post_channels(census, db)
            _wait_for(lambda: _has_counts(census, {*ids}), "restored")
            _check_counts(channels_db, census, ids)
    if not is_running:  # the process ended between the restore and its count
        with channels_db.writing() as db:
            db.restore_channel(three, later)
        with JournalCensus(label=census_label, channels_db=channels_db) as census:
            _wait_for(lambda: _has_counts(census, {*ids}), "restored")
            _check_counts(channels_db, census, ids)
    assert {sequence for sequence, _ in lines_read} == {later[0].sequence}
    expected = _expected(channels_db, _walk_plainly())
    assert _stored(channels_db) == {number: expected[number] for number in (ALL_LINES, *ids)}
    assert _whole_channels(channels_db) == {*ids}


def test_a_channel_whose_files_were_counted_without_it_is_read_in_them_at_its_restore(journal_dir, channels_db, census_label):
    ids = one, two, three = _add_channels(channels_db)
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _check_counts(channels_db, census, ids)
        with channels_db.writing() as db:
            db.archive_channel(three)
            _post_channels(census, db)
        _wait_for(lambda: _has_counts(census, {one, two}), "archived")
        with channels_db.writing() as db:
            db.add_rule(two, rule_from_query_string("prio=warning"))
            _post_channels(census, db)
        _wait_for(lambda: two in _whole_channels(channels_db), "the other's new rule counted")
        _check_counts(channels_db, census, (one, two))
        with channels_db.writing() as db:
            db.restore_channel(three, _list_later_files(db.read_channel(three).archived_us))
            _post_channels(census, db)
        _wait_for(lambda: _has_counts(census, {*ids}), "restored")
        _check_counts(channels_db, census, ids)


def test_a_deleted_channel_leaves_every_count_and_its_rows_here_and_after_a_start(journal_dir, channels_db, census_label, lines_read):
    one, two, three = _add_channels(channels_db)
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _check_counts(channels_db, census, (one, two, three))
        lines_read.clear()
        with channels_db.writing() as db:
            db.delete_channel(three)
            _post_channels(census, db)
        _wait_for(lambda: _has_counts(census, {one, two}), "deleted")
        _check_counts(channels_db, census, (one, two))
    with JournalCensus(label=census_label, channels_db=channels_db) as census:
        _check_counts(channels_db, census, (one, two))
    assert not lines_read and three not in _stored(channels_db)
