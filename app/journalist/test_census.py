# SPDX-License-Identifier: AGPL-3.0-only
"""The census pass against a past boot of the host journal, which no longer grows;
reference counts come from the journal's own matches."""

from __future__ import annotations

import os
import time
from collections import Counter
from types import SimpleNamespace

import pytest
from systemd import journal

from gannet import ipc
from gannet.linux import mqueue
import journalist.census as census_module
from journalist.census import JournalCensus, BUCKETS, Buckets, Counts, Histogram, Position, Where, Frontiers, bucket_histogram, count_entry, count_position, list_counted_values, read_boot_id
from journalist.channel_lines import ChannelWalk, LinesSnapshot
from journalist.line_tally import ChannelMinutes, ScopeTallies
from journalist.load import CountLoad, FieldTally, Part, list_journal_files, read_last_time
from journalist.source import MERGE_FLAGS


def _past_boot() -> str:
    reader = journal.Reader(MERGE_FLAGS)
    boots = {b.hex for b in reader.query_unique("_BOOT_ID")} - {read_boot_id()}
    reader.close()
    assert boots, "the journal holds no past boot — nothing static to count"
    return sorted(boots)[0]


def _contains_boot(path: str, boot: str) -> bool:
    try:
        reader = journal.Reader(files=[path])
    except OSError:
        return False  # a corrupted file: the plain Reader skips it too
    try:
        reader.add_match(_BOOT_ID=boot)
        return reader._next()
    finally:
        reader.close()


def _count_matches(**match) -> int:
    reader = journal.Reader(MERGE_FLAGS)
    reader.add_match(**match)
    n = 0
    while reader._next():
        n += 1
    reader.close()
    return n


def _load(files: list[str], start_us: int) -> tuple[Counter, dict, list[float], list[Part]]:
    """A Load over files, its Parts taken in order as the census takes them."""
    parts: list[Part] = []
    ends = {path: min(read_last_time(path), start_us) for path in files}
    walk = ChannelWalk((), LinesSnapshot(), {}, time.time_ns() // 1000)
    CountLoad(ends, start_us, parts.append, walk, {}).start().join()
    frontiers, tally, minutes, progress = Frontiers(ends, 0, start_us), Counter(), {}, []
    for part in parts:
        tally.update(part.scopes.compose_tally())
        for lines in part.scopes.by_scope.values():
            for key, per_minute in lines.minutes.items():
                minutes.setdefault(key, Counter()).update(per_minute)
        frontiers.apply_part(part)
        progress.append(frontiers.progress)
    return tally, minutes, progress, parts


@pytest.fixture(scope="module")
def counted():
    """A past boot, from the files that hold it: what the workers count of it."""
    boot = _past_boot()
    reader = journal.Reader(MERGE_FLAGS)
    reader.add_match(_BOOT_ID=boot)
    reader.seek_tail()
    end = reader._get_realtime() if reader._previous() else 0
    reader.close()
    files = [f for f in list_journal_files() if _contains_boot(f, boot)]
    tally, minutes, progress, _ = _load(files, end + 10**12)
    tally = Counter({key: n for key, n in tally.items() if key[0] == boot})
    minutes = {key: per for key, per in minutes.items() if key[0] == boot}
    return boot, tally, progress, minutes


def test_every_line_of_the_boot_is_counted_once(counted):
    boot, tally, _, _ = counted
    assert sum(n for (b, _, field, _), n in tally.items() if field == "") == _count_matches(_BOOT_ID=boot)


def test_a_units_count_is_what_matching_on_it_counts(counted):
    boot, tally, _, _ = counted
    units = Counter()
    for (_, _, field, value), n in tally.items():
        if field == "_SYSTEMD_UNIT":
            units[value] += n
    value, n = units.most_common(1)[0]
    assert n == _count_matches(_BOOT_ID=boot, _SYSTEMD_UNIT=value)


def test_the_listed_values_are_every_value_the_boots_lines_carry(counted):
    boot, tally, _, _ = counted
    reader = journal.Reader(MERGE_FLAGS)
    reader.add_match(_BOOT_ID=boot)
    carried = {"_SYSTEMD_UNIT": set(), "SYSLOG_IDENTIFIER": set(), "SYSLOG_FACILITY": set()}
    while entry := reader.get_next():
        for field, values in carried.items():
            if field in entry:
                values.add(str(entry[field]))
    reader.close()
    assert list_counted_values(tally) == {field: frozenset(values) for field, values in carried.items()}


def test_counted_values_are_per_field_across_boots_and_priorities():
    tally = {
        ("a", 3, "", ""): 4,
        ("a", 3, "_SYSTEMD_UNIT", "cron.service"): 4,
        ("b", 6, "_SYSTEMD_UNIT", "sshd.service"): 1,
        ("b", 6, "SYSLOG_FACILITY", "4"): 1,
    }
    assert list_counted_values(tally) == {
        "_SYSTEMD_UNIT": frozenset({"cron.service", "sshd.service"}),
        "SYSLOG_IDENTIFIER": frozenset(),
        "SYSLOG_FACILITY": frozenset({"4"}),
    }


def test_progress_rises_to_one(counted):
    _, _, progress, _ = counted
    assert progress == sorted(progress)
    assert progress[-1] == 1.0


class _FieldlessEntry:
    """Two lines of the host journal are this: a line whose _get_all() is empty."""

    def _get_all(self):
        return {}

    def _get_realtime(self):
        return 0


def test_a_line_without_fields_counts_under_no_boot_and_priority_7():
    tally = Counter()
    count_entry(_FieldlessEntry(), tally)
    assert tally == Counter({("", 7, "", ""): 1})


def test_the_position_of_a_minute_matches_matching_on_the_lines_before_it(counted):
    boot, tally, _, minutes = counted
    every = sorted(m for per in minutes.values() for m in per)
    middle = every[len(every) // 2]
    got = count_position(minutes, Where(boot, range(8), middle * 60_000_000, None))
    reader = journal.Reader(MERGE_FLAGS)
    reader.add_match(_BOOT_ID=boot)
    before = total = 0
    while reader._next():
        total += 1
        before += reader._get_realtime() // 60_000_000 < middle
    reader.close()
    assert got == Position(before, total)



def test_a_channels_hours_and_minutes_locate_what_count_position_does(counted):
    boot, tally, _, minutes = counted
    channel_minutes = _channel_minutes(minutes)
    every = sorted({m for per in minutes.values() for m in per})
    for minute in (every[0], every[len(every) // 3], every[-1], every[-1] + 5):
        for scope in (boot, ""):
            for priorities in (range(4), range(8), frozenset({3, 6})):
                where = Where(scope, priorities, minute * 60_000_000 + 7, None)
                assert Position(*channel_minutes.count_lines_before(scope, priorities, minute)) == count_position(minutes, where)


def test_a_channels_minutes_once_read_keep_up_with_every_line_and_part():
    def count(tallies: ScopeTallies, minutes: range) -> ScopeTallies:
        for minute in minutes:
            scope = frozenset({(0, 6), (4, 3)} if minute % 2 else {(0, 6)})
            tallies.count_line(scope, {"_BOOT_ID": b"b", "PRIORITY": b"6"}, minute * 60_000_000)
        return tallies

    kept = count(ScopeTallies(), range(50, 70))
    kept.read_channel_minutes(4)
    count(kept, range(110, 130))
    kept.add_tallies(count(ScopeTallies(), range(200, 210)))

    whole = count(count(count(ScopeTallies(), range(50, 70)), range(110, 130)), range(200, 210))
    for channel_id in (0, 4):
        assert kept.read_channel_minutes(channel_id).minutes == whole.read_channel_minutes(channel_id).minutes
        assert kept.read_channel_minutes(channel_id).hours == whole.read_channel_minutes(channel_id).hours
    assert kept.read_channel_minutes(4).count_lines_before("", range(8), 113) == (11, 25)


def _histogram(minutes, boot="", priorities=range(8), since_us=0, until_us=0) -> Buckets:
    return bucket_histogram(_channel_minutes(minutes), Histogram(boot, priorities, since_us, until_us, None))


def _channel_minutes(minutes) -> ChannelMinutes:
    channel_minutes = ChannelMinutes()
    for key, per_minute in minutes.items():
        channel_minutes.add_minutes(key, per_minute)
    return channel_minutes


def test_a_long_histogram_by_the_hour_holds_each_line_in_its_run_and_none_past_the_bounds():
    per_minute = {minute: 1 + minute % 3 for minute in range(1_000_017, 1_000_017 + 3 * BUCKETS * 60, 7)}
    minutes = {("b", 3): Counter(per_minute), ("b", 6): Counter(per_minute)}
    first, last = 1_000_317, 1_000_317 + 2 * BUCKETS * 60 + 25
    for since, until in ((0, 0), (first, 0), (0, last), (first, last)):
        buckets = _histogram(minutes, since_us=since * 60_000_000, until_us=until * 60_000_000)
        assert buckets.step_s % 3600 == 0 and buckets.start_s % 3600 == 0 and len(buckets.counts) <= BUCKETS
        expected = Counter()
        for minute, n in per_minute.items():
            if since <= minute and (not until or minute < until):
                expected[(minute * 60 - buckets.start_s) // buckets.step_s] += n
        assert [error for error, _, _ in buckets.counts] == [expected[i] for i in range(len(buckets.counts))]
        assert [rest for _, _, rest in buckets.counts] == [expected[i] for i in range(len(buckets.counts))]


def test_a_histogram_counts_each_minute_by_severity_from_the_first_to_the_last():
    minutes = {("b1", 3): Counter({100: 2}), ("b1", 4): Counter({102: 1}), ("b1", 6): Counter({100: 5, 103: 7})}
    assert _histogram(minutes) == Buckets(6000, 60, ((2, 0, 5), (0, 0, 0), (0, 1, 0), (0, 0, 7)))


def test_the_scope_is_the_boot_the_priority_and_the_time_range():
    minutes = {("b1", 3): Counter({100: 2}), ("b2", 3): Counter({100: 9}), ("b1", 6): Counter({101: 5, 105: 1})}
    assert _histogram(minutes, boot="b1", priorities=range(5)) == Buckets(6000, 60, ((2, 0, 0),))
    assert _histogram(minutes, since_us=101 * 60_000_000, until_us=103 * 60_000_000) == Buckets(6060, 60, ((0, 0, 5), (0, 0, 0)))
    assert _histogram(minutes, boot="b3") == Buckets(0, 60, ())


def test_a_long_span_merges_whole_minutes_into_at_most_buckets_runs():
    minutes = {("b1", 6): Counter({m: 1 for m in range(0, 3 * BUCKETS + 1)})}
    buckets = _histogram(minutes)
    assert buckets.step_s == 4 * 60 and len(buckets.counts) <= BUCKETS
    assert sum(rest for _, _, rest in buckets.counts) == 3 * BUCKETS + 1


@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_census_stopped_while_its_workers_read_takes_their_last_parts_before_posting_closes(channels_db):
    """A worker in the middle of a file posts its next Part after the census ends."""
    with JournalCensus(label="test-census-stop", channels_db=channels_db):
        time.sleep(0.3)  # the workers reading
    if os.path.exists("/dev/mqueue" + ipc.thread_queue("test-census-stop")):
        mqueue.unlink_message_queue(ipc.thread_queue("test-census-stop"))


def test_a_finished_count_publishes_at_most_once_a_publish_s_and_drops_no_line(channels_db, monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(census_module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    posts: list[tuple[float, int]] = []
    receiver = SimpleNamespace(post=lambda src, counts, to_obj: posts.append((clock.now, sum(counts.tally.values()))))
    census = JournalCensus(label="test-census-pace", channels_db=channels_db)
    census.tally, census.values, census.values_keys = Counter(), list_counted_values({}), 0
    census.boot, census.oldest_us, census.names = "now", 0, FieldTally()
    census.counted = Frontiers({}, 0, 0)
    census.note_counts, census.waiting_counts, census.from_store = {}, {}, False
    census.machines = set()
    census.channel_count = SimpleNamespace(unpublished=False, compose_channel_counts=dict, compose_channel_scopes=dict, channels=(), archived=())
    assert census.counted.done
    census.subscribers = {object(): receiver}
    census.lines, census.published, census.published_at = 0, 0, 0.0

    for step in range(16):  # a line on each of 11 ticks, then quiet ones
        clock.now = 100.0 + step * 0.25
        if step <= 10:
            census.tally[("now", 6, "", "")] += 1
            census.lines += 1
        census.publish_counts()

    assert posts == [(100.0, 1), (101.0, 5), (102.0, 9), (103.0, 11)]


def test_a_field_tally_counts_names_and_keeps_a_one_line_example_of_each():
    first, second = FieldTally(), FieldTally()
    first.count_line({"MESSAGE": b"one\ttwo\n" + b"x" * 200, "TASK_ID": b"7"})
    first.count_line({"MESSAGE": b"later", "BLOB": b"\x00\x01"})
    second.count_line({"TASK_ID": b"8", "_COMM": [b"a", b"b"]})
    first.add_tally(second)
    assert first.lines == Counter({"MESSAGE": 2, "TASK_ID": 2, "_COMM": 1, "BLOB": 1})
    assert first.examples["MESSAGE"].startswith("one two ⏎ xx") and len(first.examples["MESSAGE"]) < 90
    assert first.examples["BLOB"] == "(not printable, 2 characters)"
    assert first.examples["TASK_ID"] == "7" and first.examples["_COMM"] == "a b"


def test_the_loads_field_names_are_the_ones_the_boots_files_carry(counted):
    boot, _, _, _ = counted
    path = min((f for f in list_journal_files() if _contains_boot(f, boot)), key=os.path.getsize)
    end = read_last_time(path)
    _, _, _, parts = _load([path], end)
    names = FieldTally()
    for part in parts:
        names.add_tally(part.names)

    reader, carried = journal.Reader(files=[path]), Counter()
    while reader._next():
        carried.update(reader._get_all().keys())
    reader.close()
    assert names.lines == carried and names.examples.keys() == carried.keys()
