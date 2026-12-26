# SPDX-License-Identifier: AGPL-3.0-only
"""census.py — JournalCensus: line counts per (boot, priority, field, value), for the dropdowns.

PASS     load.py's workers post Parts, merged here (any order adds up the same); their
         frontiers say how far back every line is read: the progress, the RAM index's floor.
FOLLOW   one Reader, on the last line at start, counts what is appended; workers skip newer.
PUBLISH  Counts to every subscriber, at most once a PUBLISH_S, when the tally or the channels changed.
VALUES   each SOURCE_FIELDS field's values in the tally, for the source dropdown: listed anew
         when the tally gains keys, never read off the journal.
FIELDS   every journal field's name, its lines and an example value: the open= pages.
SAVED    each journal file's own count, in channels.db3: a start sums them and reads only the lines
         after them. A file is saved by the reading that counted it, at a start or once a rotation
         has closed it, never by the follower: its lines come from many files at once.
GONE     a file journald dropped: its saved count is taken out of every count here.
PAGES    .counts, the last Counts published, whole and never changed: the page workers read it.
RAM      a Load of its own, once the count is done, and the follower fill the search's index
         (RamFill); the bar switches it off and on.
CHANNELS each channel's lines, and those in none: counted by the pass's Load, then by the follower;
         a changed rule walks the files anew (ChannelCounter), the last counts shown meanwhile.
         Which lines they are is kept in channels.db3.
WHERE    Where(boot, priorities, time) -> Position, exact to the minute.
HISTO    Histogram(...) -> Buckets: at most BUCKETS runs of whole minutes, by severity.
KEY      field "" counts every line once; SOURCE_FIELDS only lines carrying it. No PRIORITY
         counts as 7, no _BOOT_ID as boot "": as the Reader's matches do.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from contextlib import contextmanager
from itertools import chain, islice
from dataclasses import dataclass, field
from typing import Any, ClassVar, Generator, Iterable, Iterator

from systemd import journal

from gannet.eqtp import EventQueueThread
from gannet.hsm import INITIAL_STATE, Engine, EventReceiver, Machine, State
from gannet.hsm.engine import ThreadHsmEngine
from gannet.io_types import StateExit
from gannet.thread import PollerShutdown
from gannet.websocket.server import Flush, Flushed
from journalist.channel_lines import ChannelTallies, ChannelWalk, LineRanges, LineRuns, LinesSnapshot, PartTally, compose_hour_levels, compose_status, list_count_terms, merge_signals, read_line_number
from journalist.channels import ChannelsDB
from journalist.line_tally import ChannelMinutes, Key, Minutes, ScopeTallies, count_fields, decode_field, subtract_counts
from journalist.load import CountLoad, FieldTally, FileCount, FileKey, GoneFiles, IndexLoad, Load, Part, list_journal_files, read_file_ids, read_journal_files, read_last_time, read_line_runs
from journalist.ram_index import Fill, RamIndex, SetRam, read_message, return_freed_memory
from journalist.source import ALL_LINES, DEFAULT_LINES, MERGE_FLAGS, SOURCE_FIELDS, UNSORTED, Channel, Priorities, list_hiding_channels

log = logging.getLogger(__name__)

TICK_S = 0.2
PUBLISH_S = 1.0
STORE_S = 10.0  # the channels' appended lines, to channels.db3
BUCKETS = 600
_SEVERITY = (0, 0, 0, 0, 1, 2, 2, 2)  # priority -> error (emerg..err), warning, rest


@dataclass(frozen=True)
class Subscribe:
    receiver: EventQueueThread


@dataclass(frozen=True)
class Unsubscribe:
    pass


@dataclass(frozen=True)
class Where:
    """boot: "" for all boots."""
    boot: str
    priorities: Priorities
    ts_us: int
    receiver: EventQueueThread
    channel_id: int = ALL_LINES


@dataclass(frozen=True)
class Position:
    before: int  # lines in scope before the Where's minute
    total: int


@dataclass(frozen=True)
class Histogram:
    """boot: "" for all boots; since_us / until_us: 0 for no bound."""
    boot: str
    priorities: Priorities
    since_us: int
    until_us: int
    receiver: EventQueueThread
    channel_id: int = ALL_LINES


@dataclass(frozen=True)
class Buckets:
    """counts[i]: (error, warning, rest) lines in [start_s + i*step_s, +step_s); () when none in scope."""
    start_s: int
    step_s: int
    counts: tuple[tuple[int, int, int], ...]


def bucket_histogram(lines: ChannelMinutes, request: Histogram) -> Buckets:
    """Over a long span the runs are whole hours, summed by the hour: only the hours a bound cuts
    are read by the minute."""
    keys = [
        key
        for key in lines.hours
        if (not request.boot or key[0] == request.boot) and key[1] in request.priorities
    ]
    if not keys:
        return Buckets(0, 60, ())

    first = request.since_us // 60_000_000 if request.since_us else min(map(lines.find_first_minute, keys))
    last = (request.until_us - 1) // 60_000_000 if request.until_us else max(map(lines.find_last_minute, keys))
    if last < first:
        return Buckets(0, 60, ())

    start, step = first, -(-(last - first + 1) // BUCKETS)
    by_hours = step >= 60
    if by_hours:
        start = first // 60 * 60
        step = -(-(last - start + 1) // (BUCKETS * 60)) * 60
    counts = [[0, 0, 0] for _ in range((last - start) // step + 1)]
    for key in keys:
        severity = _SEVERITY[key[1]]
        for minute, n in lines.list_runs(key, first, last) if by_hours else lines.minutes[key].items():
            if first <= minute <= last:
                counts[(minute - start) // step][severity] += n
    return Buckets(start * 60, step * 60, tuple(map(tuple, counts)))


def count_position(minutes: Minutes, where: Where) -> Position:
    minute = where.ts_us // 60_000_000
    before = total = 0
    for (boot, priority), per_minute in minutes.items():
        if (where.boot and boot != where.boot) or priority not in where.priorities:
            continue
        for m, n in per_minute.items():
            total += n
            before += n if m < minute else 0
    return Position(before, total)


def list_counted_values(tally: Iterable[Key]) -> dict[str, frozenset[str]]:
    """Each SOURCE_FIELDS field's values the tally holds lines of, in any boot or priority."""
    values: dict[str, set[str]] = {field: set() for field in SOURCE_FIELDS}
    for _boot, _priority, field, value in tally:
        if field:
            values[field].add(value)
    return {field: frozenset(members) for field, members in values.items()}


@dataclass(frozen=True)
class FieldCount:
    """One journal field: the lines carrying it; a value it had, cut."""
    lines: int
    example: str


@dataclass(frozen=True)
class SetChannels:
    """Every channel as channels.db3 holds them now: after each write of it."""
    channels: tuple[Channel, ...]
    archived: tuple[Channel, ...] = ()


@dataclass(frozen=True)
class SetNoteCounts:
    """As channels.db3 holds them now: after each write of a note."""
    note_counts: dict[int, int]
    waiting_counts: dict[int, int]


@dataclass(frozen=True)
class ChannelCount:
    """day_lines: of the last DAY_HOURS, to the minute; day: lines in each of the last DAY_HOURS clock
    hours, the current one last, so less than day_lines; hour_levels: what each of them was
    (compose_hour_levels)."""
    total: int
    new: int  # since the owner last had it open
    last_us: int  # 0: no line
    day_lines: int
    day: tuple[int, ...]
    status: str = ""  # one of MARKER_LEVELS (compose_status); "": no line in those hours
    hour_levels: tuple[str, ...] = ()

    def list_figures(self) -> tuple[int | str, int | str, int]:
        """new, day, total."""
        return self.new, self.day_lines, self.total


@dataclass(frozen=True)
class StoreCount:
    """A channel's, as the last run stored it and the follower added: until this run's count is done."""
    total: int
    last_us: int
    status: ClassVar[str] = ""  # not known yet

    def list_figures(self) -> tuple[int | str, int | str, int]:
        return "counting", "counting", self.total


@dataclass(frozen=True)
class Counts:
    """progress: share of the pass's time span walked, 1.0 once the oldest line is counted;
    oldest_us: the journal's first line, read when the pass started (0: an empty journal)."""
    tally: dict[Key, int]
    values: dict[str, frozenset[str]]  # list_counted_values of the tally
    boot: str
    progress: float
    oldest_us: int
    fields: dict[str, FieldCount]  # every journal field's name met so far
    channels: dict[int, ChannelCount | StoreCount] = field(default_factory=dict)  # the built-in ones too
    channel_list: tuple[Channel, ...] = ()  # the active ones, by level, then number
    # a channel's lines, the built-in ones' too, by the priority they have in it; absent: not counted yet
    scopes: dict[int, tuple[tuple[int, dict[Key, int]], ...]] = field(default_factory=dict)
    note_counts: dict[int, int] = field(default_factory=dict)  # a channel with none is not in it
    machines: frozenset[str] = frozenset()  # the host names in the journal: past one, each line shows its own
    from_store: bool = False  # the pass began at the saved counts: what progress leaves is the lines since
    archived: tuple[Channel, ...] = ()  # by level, then number; in no count
    waiting_counts: dict[int, int] = field(default_factory=dict)  # notes the owner has to decide on; a channel with none is not in it


class Tick:
    """Paces the publishing."""


def read_oldest_us() -> int:
    """The journal's first line, µs; 0 when it is empty."""
    reader = journal.Reader(MERGE_FLAGS)
    try:
        reader.seek_head()
        return reader._get_realtime() if reader._next() else 0
    finally:
        reader.close()


def read_newest_us() -> int:
    reader = journal.Reader(MERGE_FLAGS)
    try:
        reader.seek_tail()
        return reader._get_realtime() if reader._previous() else 0
    finally:
        reader.close()


def count_visit_minute(visit_us: int, lines: LineRanges) -> int:
    """The lines after a visit in the visit's own minute: the minutes' counts do not part them."""
    reader = journal.Reader(MERGE_FLAGS)
    try:
        reader.seek_realtime((visit_us + 1) / 1_000_000)
        count = 0
        while reader._next() and (us := reader._get_realtime()) // 60_000_000 == visit_us // 60_000_000:
            count += us > visit_us and lines.has_line(*read_line_number(reader._get_cursor()))
        return count
    finally:
        reader.close()


def read_boot_id() -> str:
    with open("/proc/sys/kernel/random/boot_id") as boot_file:
        return boot_file.read().strip().replace("-", "")


def count_entry(reader: journal.Reader, tally: Counter) -> tuple[dict, int]:
    """The Reader's current line into the tally; _get_all, not _get: an absent field is a None.
    Its fields and time."""
    fields, us = reader._get_all(), reader._get_realtime()
    count_fields(fields, tally)
    return fields, us


@dataclass(frozen=True)
class Begin:
    """The loop runs: the Load may start."""


@dataclass(frozen=True)
class CountDone:
    """The counting Load read every file."""


@dataclass(frozen=True)
class AppendedLine:
    """A line the follower read."""
    message: bytes
    us: int


@dataclass(frozen=True)
class AppendedBatch:
    """The follower read to the journal's end."""


class Frontiers:
    """Frontiers of unfinished files: newer lines are read."""

    def __init__(self, files: dict[str, int], oldest_us: int, start_us: int):
        self.left: dict[str, int] = dict(files)
        self.file_count: int = len(files)
        self.oldest_us: int = oldest_us
        self.start_us: int = start_us

    def apply_part(self, part: Part) -> None:
        if part.done:
            self.left.pop(part.path, None)
        else:
            self.left[part.path] = part.frontier_us

    @property
    def floor(self) -> int:
        return max(self.left.values(), default=0)

    @property
    def done(self) -> bool:
        return not self.left

    @property
    def progress(self) -> float:
        if self.done:
            return 1.0
        return min((self.start_us - self.floor) / max(self.start_us - self.oldest_us, 1), 0.99)


@dataclass(frozen=True)
class RamPart:
    """A Part for RAM alone; frontiers: its Load's."""
    frontiers: Frontiers
    part: Part


class RamFill(Machine):
    """The RAM index: off, waiting for the count, or filled by a Load of its own, then followed."""

    CHART = lambda: {  # noqa: E731
        INITIAL_STATE: (RamOff, RamWaiting, RamFromOwnLoad),
        CountDone: None,
        RamPart: None,
        RamOff: {
            SetRam: (None, RamFromOwnLoad),
            AppendedLine: None,
            AppendedBatch: None,
            RamOffByBar: {},
        },
        RamWaiting: {
            SetRam: (None, RamOffByBar),
            AppendedLine: None,
            AppendedBatch: None,
            CountDone: RamFromOwnLoad,
        },
        RamOn: {
            SetRam: (None, RamOffByBar),
            AppendedLine: None,
            AppendedBatch: None,
            RamFromOwnLoad: {
                RamPart: (None, RamFollowing),
            },
            RamFollowing: {},
        },
    }

    def __init__(self, engine: Engine, parent: EventReceiver, index: RamIndex | None, loads: list[Load],
                 oldest_us: int, start_us: int, counting: bool):
        """loads: the census's, every Load started is added. counting: a CountDone will come."""
        super().__init__(engine, parent)
        self.index: RamIndex | None = index
        self.loads: list[Load] = loads
        self.oldest_us: int = oldest_us
        self.start_us: int = start_us
        self.counting: bool = counting
        self.fill: Fill  # in RamOn
        self.frontiers: Frontiers  # in RamFromOwnLoad
        self.load: Load  # in RamFromOwnLoad


class RamTop(State, machine=RamFill):
    def init(self, me: RamFill):
        if me.index is None or not me.index.on:
            return RamOff
        return RamWaiting if me.counting else RamFromOwnLoad

    def on_CountDone(self, me: RamFill, src: object, ev: CountDone):
        log.debug(f"{me.state.__name__}: CountDone: the switch was used while the count went on")

    def on_RamPart(self, me: RamFill, src: object, ev: RamPart):
        log.debug(f"{me.state.__name__}: a RamPart of {ev.part.path}: its Load was stopped by the switch")


class RamOff(RamTop):
    def on_SetRam(self, me: RamFill, src: object, ev: SetRam):
        """From the last line now; the follower feeds what comes after."""
        if ev.on and me.index.on:
            me.start_us = read_newest_us()
            return RamFromOwnLoad
        log.debug(f"SetRam({ev.on}) with RAM search off: off already, or switched again meanwhile")
        return None

    def on_AppendedLine(self, me: RamFill, src: object, ev: AppendedLine):
        pass  # noisy: one a journal line

    def on_AppendedBatch(self, me: RamFill, src: object, ev: AppendedBatch):
        pass  # noisy: one a journal wakeup


class RamOffByBar(RamOff):
    """Off from the bar."""

    def entry(self, me: RamFill):
        """After RamFromOwnLoad's exit stopped its Load: nothing adds to the emptied index."""
        me.index.clear()
        return_freed_memory()
        log.info("RAM search off from the bar: emptied")


class RamWaiting(RamTop):
    """The count has the cores first."""

    def on_SetRam(self, me: RamFill, src: object, ev: SetRam):
        if not ev.on:
            return RamOffByBar
        log.debug("SetRam(True) with RAM search on already: it waits for the count")
        return None

    def on_AppendedLine(self, me: RamFill, src: object, ev: AppendedLine):
        pass  # noisy: one a journal line; the Load reads it

    def on_AppendedBatch(self, me: RamFill, src: object, ev: AppendedBatch):
        pass  # noisy: one a journal wakeup

    def on_CountDone(self, me: RamFill, src: object, ev: CountDone):
        """From the last line now; the follower feeds what comes after."""
        me.start_us = read_newest_us()
        return RamFromOwnLoad


class RamOn(RamTop):
    """A Fill is up."""

    def entry(self, me: RamFill):
        me.fill = Fill(me.index, me.oldest_us, me.start_us)

    def on_SetRam(self, me: RamFill, src: object, ev: SetRam):
        if not ev.on:
            return RamOffByBar
        log.debug("SetRam(True) with RAM search on already")
        return None

    def on_AppendedLine(self, me: RamFill, src: object, ev: AppendedLine):
        me.fill.add_appended_line(ev.message, ev.us)

    def on_AppendedBatch(self, me: RamFill, src: object, ev: AppendedBatch):
        me.fill.seal_due_lines()


class RamFromOwnLoad(RamOn):
    """Every file's messages read."""

    def entry(self, me: RamFill):
        files = {
            path: min(read_last_time(path), me.start_us)
            for path in list_journal_files()
        }
        me.frontiers = frontiers = Frontiers(files, me.oldest_us, me.start_us)
        me.load = IndexLoad(
            files,
            me.start_us,
            lambda part: me.post(me, RamPart(frontiers, part)),
            me.index
        ).start()
        me.will[me.load] = me.load.stop
        me.loads.append(me.load)

    def exit(self, me: RamFill):
        me.will.pop(me.load)()

    def on_RamPart(self, me: RamFill, src: object, ev: RamPart):
        """A Load the switch stopped has Parts queued still: its files are not this one's."""
        if ev.frontiers is not me.frontiers:
            return RamTop.on_RamPart(self, me, src, ev)
        me.frontiers.apply_part(ev.part)
        me.index.set_read_floor(me.frontiers.floor)
        if not me.frontiers.done:
            return None
        me.fill.finish_filling()
        return RamFollowing


class RamFollowing(RamOn):
    """Only appended lines arrive."""


class CountPass(Machine):
    """The first pass over the files: counting, then counted."""

    CHART = lambda: {  # noqa: E731
        INITIAL_STATE: (Counting, Counted),
        Counting: {
            Begin: None,
            Part: (None, Counted),
        },
        Counted: {},
    }

    def __init__(self, engine: Engine, parent: EventReceiver, frontiers: Frontiers, load: Load, ram: RamFill,
                 tally: Counter, names: FieldTally):
        super().__init__(engine, parent)
        self.frontiers: Frontiers = frontiers
        self.load: Load = load
        self.ram: RamFill = ram
        self.tally: Counter = tally
        self.names: FieldTally = names
        self.since: float  # the log's: in Counting
        self.lines: int = 0


class CountTop(State, machine=CountPass):
    def init(self, me: CountPass):
        return Counted if me.frontiers.done else Counting

    def on_Part(self, me: CountPass, src: object, ev: Part):
        assert False, f"{me.state.__name__}: a Part with every file read: {ev.path}"


class Counting(CountTop):
    def entry(self, me: CountPass):
        """The Load's workers post: started once the thread's loop takes posts."""
        me.will[me.load] = me.load.stop
        me.post(me, Begin())

    def exit(self, me: CountPass):
        me.will.pop(me.load)()
        return_freed_memory()

    def on_Begin(self, me: CountPass, src: object, ev: Begin):
        me.load.start()
        me.since = time.monotonic()

    def on_Part(self, me: CountPass, src: object, ev: Part):
        me.lines += ev.lines
        me.tally.update(ev.scopes.compose_tally())
        me.names.add_tally(ev.names)
        me.frontiers.apply_part(ev)
        if not me.frontiers.done:
            return None

        took = time.monotonic() - me.since
        log.info(f"counted: {me.lines:,} lines in {me.frontiers.file_count} files, {took:.1f} s "
                 f"({me.lines / max(took, 1e-6):,.0f} lines/s)")
        me.ram.post(me, CountDone())
        return Counted


class Counted(CountTop):
    """Every file read; only the follower counts."""


@dataclass(frozen=True)
class ChannelPart:
    """A Part's channel lines; walk: the reading of the files they belong to."""
    walk: ChannelWalk
    part: Part


@dataclass(frozen=True)
class FilesChanged:
    """Files were rotated, or journald dropped the gone ones."""
    gone: GoneFiles


@dataclass(frozen=True)
class ReadStore:
    """JournalCensus to itself, its first event: the saved counts read, the count begun."""


@dataclass(frozen=True)
class EvictSlice:
    """The next step of taking gone files' lines out of the channels'."""


class ChannelCounter(Machine):
    """The channels' lines: from the counting Load, from a Load of its own, or counted. The follower
    adds to both counts, the one shown and the fresh one.

    STORED   channels.db3 holds the ranges of the last finished count, the follower's lines each
             STORE_S, and each file's count. The next start goes on from them: only a line no range
             holds meets the rules.
    LEFT     a channel archived or deleted: its lines leave the scopes in RAM, nothing is read.
    RESTORED a channel the store knows in part: the files the store has not whole are read, and the
             lines its ranges had are its own already.
    CLOSED   a rotated file's lines since its saved count are read once more and saved, so that a
             start reads the open files alone. The follower has counted them: they go to the store only.
    """

    CHART = lambda: {  # noqa: E731
        INITIAL_STATE: (ChannelsFromCount, ChannelsCounted),
        ChannelPart: None,
        SetChannels: (None, ChannelsFromWalk, ChannelsCounted),
        EvictSlice: None,
        ChannelsCounting: {
            ChannelPart: (None, ChannelsCounted, ChannelsFromWalk),
            ChannelsFromCount: {},
            ChannelsFromWalk: {
                ChannelPart: (None, ChannelsCounted, ChannelsFromWalk),
            },
        },
        ChannelsCounted: {
            FilesChanged: (None, ChannelsFromClosed),
        },
        ChannelsFromClosed: {
            ChannelPart: (None, ChannelsCounted),
        },
    }

    def __init__(self, engine: Engine, parent: EventReceiver, channels_db: ChannelsDB, loads: list[Load],
                 frontiers: Frontiers, gone: GoneFiles):
        """loads: the census's; frontiers: the counting Load's; gone: since the last run."""
        super().__init__(engine, parent)
        self.channels_db: ChannelsDB = channels_db
        self.loads: list[Load] = loads
        self.frontiers: Frontiers = frontiers
        self.followed_us: int = frontiers.start_us  # the follower's last line
        self.last_numbers: dict[str, int] = {}  # sequence -> the follower's last line
        with channels_db.reading() as db:
            channels, self.archived = db.read_channels(), db.read_archived_channels()
        self.channels: tuple[Channel, ...] = channels  # as channels.db3 has them now
        self.has_count: bool = False  # shown is a finished count, not the snapshot
        self.names: FieldTally = self.begin_count(channels)  # the saved counts'
        self.shown: ChannelTallies = self.compose_snapshot_tallies(channels)
        for _ in self.evict_files(gone):
            pass  # at the start: no thread waits for this one yet
        self.store_at: float = time.monotonic()
        self.unpublished: bool = False
        self.eviction: Iterator[None] = iter(())  # of files gone since the start
        self.closed: list[str] = []  # rotated files with lines their saved count has not
        self.load: Load  # in ChannelsFromWalk, ChannelsFromClosed

    def compose_snapshot_tallies(self, channels: tuple[Channel, ...]) -> ChannelTallies:
        """Of the channels the store has whole; a built-in one when none it leaves out is missing."""
        whole = tuple(channel for channel in channels if channel.id in self.snapshot.by_channel)
        built_ins = tuple(
            channel_id
            for channel_id in (UNSORTED, DEFAULT_LINES)
            if self.snapshot.all_lines.by_sequence and set(list_hiding_channels(channel_id, channels)) <= set(whole)
        )
        return ChannelTallies(whole, self.snapshot, built_ins)

    def begin_count(self, channels: tuple[Channel, ...]) -> FieldTally:
        """From the counts the store has whole: the names in them. None whole: every file."""
        with self.channels_db.reading() as db:
            counted_to = db.read_counted_lines()
            snapshot = db.read_snapshot() if counted_to or not self.has_count else self.shown.compose_snapshot()
            scopes, names = db.read_file_counts(db.list_whole_files())
            signals = db.read_signals()
        self.snapshot: LinesSnapshot = snapshot
        self.begin_walk(channels)
        if not counted_to:
            return names

        self.counted_to, self.from_store = counted_to, True
        self.fresh = ChannelTallies(channels, snapshot)
        self.fresh.scopes = scopes
        for channel in channels:
            merge_signals(self.fresh.by_channel[channel.id].signals, signals.get(channel.id, {}))
        return names

    def drop_channels(self, channels: tuple[Channel, ...]) -> None:
        """LEFT: channels, those that stay, each as it is counted."""
        self.store_due_lines(0.0)
        self.shown = self.fresh = self.shown.keep_channels(channels)
        self.count_recent_lines()

    def begin_walk(self, channels: tuple[Channel, ...]) -> None:
        """Every file whole."""
        self.files_walk: ChannelWalk = ChannelWalk(channels, self.snapshot, dict(self.last_numbers), time.time_ns() // 1000)
        self.parts: list[dict[int, PartTally]] = []
        self.file_parts: dict[str, list[Part]] = {}  # by path, until its last one
        self.file_keys: list[FileKey] = []  # stored by this reading
        self.fresh: ChannelTallies = ChannelTallies(channels, LinesSnapshot())
        self.counted_to: dict[FileKey, int] = {}  # the reading goes on from here
        self.from_store: bool = False  # fresh began at the saved counts

    def store_file_part(self, part: Part) -> None:
        """A file's count is stored with its last Part."""
        parts = self.file_parts.setdefault(part.path, [])
        parts.append(part)
        if not part.done:
            return
        del self.file_parts[part.path]
        if part.key is None or not part.line_last:  # it did not open, or has no line since its count
            return

        scopes, names, signals = ScopeTallies(), FieldTally(), {}
        for each in parts:
            scopes.add_tallies(each.scopes)
            names.add_tally(each.names)
            for channel_id, tally in each.channels.items():
                merge_signals(signals.setdefault(channel_id, {}), tally.signals)
        with self.channels_db.writing() as db:
            db.store_file_count(FileCount(part.key, part.counted_to, part.line_last, scopes, names, signals))
        self.file_keys.append(part.key)

    def finish_count(self) -> None:
        """Every file read: the fresh count is the one shown, and the store has it."""
        if self.from_store and self.snapshot.partial:
            self.fresh.settle_built_in_lines()
        self.shown, self.has_count = self.fresh, True
        self.count_recent_lines()
        with self.channels_db.writing() as db:
            if self.from_store and not self.snapshot.partial:
                db.store_appended_lines(self.fresh)
            else:
                db.store_walk(self.fresh)
            db.mark_files_whole(self.file_keys, self.fresh.channels)
        self.fresh.clear_unstored()
        self.store_at = time.monotonic()
        log.info(f"channel lines stored: {len(self.fresh.channels)} channels, {len(self.file_keys)} files counted")

    def count_recent_lines(self) -> None:
        visit_minutes = {
            channel_id: count_visit_minute(tally.visit_us, tally.lines)
            for channel_id, tally in self.shown.by_channel.items()
            if tally.visit_us
        }
        self.shown.count_recent_lines(time.time_ns() // 1000, visit_minutes)
        self.unpublished = True

    def evict_files(self, gone: GoneFiles) -> Iterator[None]:
        """Their lines out of the channels' ranges, here and in the store. A file's numbers are not
        all its own: another file of the sequence was written at the same time."""
        for key, line_last in gone.files:
            runs = LineRuns()
            for path in list_journal_files():
                yield from read_line_runs(path, key, line_last, runs)
            span = LineRanges.from_ranges([(key.sequence, key.line_first, line_last)])
            evicted = span.subtract_lines(runs.compose_ranges())
            for tallies in self.list_tallies():
                yield from tallies.evict_lines(evicted)
            with self.channels_db.writing() as db:
                db.store_line_ranges(self.shown, key.sequence, line_last)
            self.unpublished = True

    def list_tallies(self) -> tuple[ChannelTallies, ...]:
        return (self.fresh,) if self.shown is self.fresh else (self.shown, self.fresh)

    def count_appended_line(self, fields: dict, cursor: str, us: int) -> None:
        sequence, number = read_line_number(cursor)
        self.followed_us = max(self.followed_us, us)
        self.last_numbers[sequence] = max(self.last_numbers.get(sequence, 0), number)
        for tallies in self.list_tallies():
            tallies.count_line(fields, sequence, number, us)

    def store_visits(self, channels: tuple[Channel, ...]) -> None:
        for tallies in self.list_tallies():
            for channel in channels:
                tally = tallies.by_channel.get(channel.id)
                if tally is not None and tally.visit_us != channel.visit_us:
                    tally.mark_visit(channel.visit_us)
        self.unpublished = True

    def store_due_lines(self, wait_s: float) -> None:
        """The follower's lines, wait_s after the last store; not beside a walk, whose end stores all."""
        if self.shown is not self.fresh or time.monotonic() - self.store_at < wait_s:
            return
        self.store_at = time.monotonic()
        if self.shown.by_channel[ALL_LINES].unstored:
            with self.channels_db.writing() as db:
                db.store_appended_lines(self.shown)
            self.shown.clear_unstored()

    @property
    def scope_tallies(self) -> ChannelTallies:
        """The finished count's; the first one's as it goes."""
        return self.shown if self.has_count else self.fresh

    def compose_channel_scopes(self) -> dict[int, tuple[tuple[int, dict[Key, int]], ...]]:
        """A channel added since is absent."""
        scopes = {channel_id: () for channel_id in self.scope_tallies.by_channel}
        for scope, lines in self.scope_tallies.scopes.by_scope.items():
            tally = dict(lines.tally)
            for channel_id, priority in scope:
                scopes[channel_id] += ((priority, tally),)
        return scopes

    def read_channel_minutes(self, channel_id: int) -> ChannelMinutes:
        return self.scope_tallies.scopes.read_channel_minutes(channel_id)

    def compose_channel_counts(self) -> dict[int, ChannelCount | StoreCount]:
        """A channel added since the last finished count is absent."""
        now_us = time.time_ns() // 1000
        tallies = self.shown.by_channel
        if not self.has_count:
            return {
                channel_id: StoreCount(tally.total, tally.last_us)
                for channel_id, tally in tallies.items()
            }
        return {
            channel_id: ChannelCount(
                tally.total,
                tally.new,
                tally.last_us,
                tally.count_day_lines(now_us),
                tally.list_hour_lines(now_us),
                compose_status(tally.signals, now_us),
                compose_hour_levels(tally.signals, now_us)
            )
            for channel_id, tally in tallies.items()
        }


class ChannelsTop(State, machine=ChannelCounter):
    def init(self, me: ChannelCounter):
        if not me.frontiers.done:
            return ChannelsFromCount
        me.finish_count()
        return ChannelsCounted

    def on_EvictSlice(self, me: ChannelCounter, src: object, ev: EvictSlice):
        """A step, then the next one posted: the pages' questions are answered between them."""
        for _ in me.eviction:
            me.post(me, EvictSlice())
            break

    def on_ChannelPart(self, me: ChannelCounter, src: object, ev: ChannelPart):
        log.debug(f"{me.state.__name__}: a ChannelPart of {ev.part.path}: another walk began since")

    def on_SetChannels(self, me: ChannelCounter, src: object, ev: SetChannels):
        """The rules as they are counted: only the owner's visits changed."""
        me.channels, me.archived = ev.channels, ev.archived
        me.unpublished = True
        counted, terms = list_count_terms(me.fresh.channels), list_count_terms(ev.channels)
        if counted == terms:
            me.store_visits(ev.channels)
            return None
        for _ in me.eviction:
            pass  # to its end: the ranges are copied below
        if me.state is ChannelsCounted and terms.items() <= counted.items():
            me.drop_channels(ev.channels)
            return None
        me.begin_count(ev.channels)
        me.unpublished = True
        if list_journal_files():
            return ChannelsFromWalk
        me.finish_count()
        return ChannelsCounted


class ChannelsCounting(ChannelsTop):
    def on_ChannelPart(self, me: ChannelCounter, src: object, ev: ChannelPart):
        if ev.walk is not me.files_walk:
            return ChannelsTop.on_ChannelPart(self, me, src, ev)
        if ev.part.channels:  # none: a file that did not open
            me.parts.append(ev.part.channels)
            me.fresh.scopes.add_tallies(ev.part.scopes)
        me.store_file_part(ev.part)
        if not me.frontiers.done:
            return None

        me.fresh.add_parts(me.parts)
        me.parts = []
        in_store, in_files = me.fresh.by_channel[ALL_LINES].total, me.fresh.scopes.count_lines()
        if me.from_store and in_store > in_files:
            log.warning(f"the store has {in_store - in_files:,} lines no journal file has: every file is read again")
            if me.has_count:
                me.snapshot = me.shown.compose_snapshot()
            me.begin_walk(me.channels)
            return ChannelsFromWalk
        me.finish_count()
        return ChannelsCounted


class ChannelsFromCount(ChannelsCounting):
    """The first pass counts them; its frontiers are moved by CountPass."""


class ChannelsFromWalk(ChannelsCounting):
    """The channels changed: every file the store has not whole read again, up to the follower's last line."""

    def entry(self, me: ChannelCounter):
        files = {
            path: min(read_last_time(path), me.followed_us)
            for path in list_journal_files()
        }
        me.frontiers = Frontiers(files, 0, me.followed_us)
        walk = me.files_walk
        me.load = CountLoad(
            files,
            me.followed_us,
            lambda part: me.post(me, ChannelPart(walk, part)),
            walk,
            me.counted_to
        ).start()
        me.will[me.load] = me.load.stop
        me.loads.append(me.load)

    def exit(self, me: ChannelCounter):
        me.will.pop(me.load)()
        me.loads.remove(me.load)

    def on_ChannelPart(self, me: ChannelCounter, src: object, ev: ChannelPart):
        if ev.walk is me.files_walk:
            me.frontiers.apply_part(ev.part)
        return ChannelsCounting.on_ChannelPart(self, me, src, ev)


class ChannelsCounted(ChannelsTop):
    """Only the follower counts."""

    def on_FilesChanged(self, me: ChannelCounter, src: object, ev: FilesChanged):
        if ev.gone.files:
            me.shown.scopes.subtract_tallies(ev.gone.scopes)
            me.count_recent_lines()
            me.eviction = chain(me.eviction, me.evict_files(ev.gone))
            me.post(me, EvictSlice())
        with me.channels_db.reading() as db:
            me.counted_to = db.read_counted_lines()
        me.closed = [
            file.path
            for file in read_journal_files()
            if file.is_closed and file.line_last > me.counted_to.get(file.key, 0)
        ]
        return ChannelsFromClosed if me.closed else None


class ChannelsFromClosed(ChannelsTop):
    """The rotated files' lines since their saved counts read, for the store."""

    def entry(self, me: ChannelCounter):
        now_us = time.time_ns() // 1000
        files = {
            path: read_last_time(path)
            for path in me.closed
        }
        me.frontiers = Frontiers(files, 0, now_us)
        me.file_keys = []
        me.files_walk = walk = ChannelWalk(me.shown.channels, me.shown.compose_snapshot(), {}, now_us)
        me.load = CountLoad(
            files,
            max(files.values()),  # a closed file has no line left to the follower
            lambda part: me.post(me, ChannelPart(walk, part)),
            walk,
            me.counted_to
        ).start()
        me.will[me.load] = me.load.stop
        me.loads.append(me.load)

    def exit(self, me: ChannelCounter):
        me.will.pop(me.load)()
        me.loads.remove(me.load)
        return_freed_memory()

    def on_ChannelPart(self, me: ChannelCounter, src: object, ev: ChannelPart):
        if ev.walk is not me.files_walk:
            return ChannelsTop.on_ChannelPart(self, me, src, ev)
        me.frontiers.apply_part(ev.part)
        me.store_file_part(ev.part)
        if not me.frontiers.done:
            return None

        me.store_due_lines(0.0)
        with me.channels_db.writing() as db:
            db.mark_files_whole(me.file_keys, me.shown.channels)
        log.info(f"rotated files counted: {len(me.file_keys)}")
        return ChannelsCounted


class JournalCensus(ThreadHsmEngine, EventQueueThread):
    """Every line once, then each appended one."""

    def __init__(self, label: str = "journal-census", index: RamIndex | None = None, *, channels_db: ChannelsDB):
        """channels_db: read at the start, SetChannels after; written by this thread: the lines."""
        super().__init__(label)
        self.channels_db: ChannelsDB = channels_db
        self.index: RamIndex | None = index
        if index is not None:
            index.owner = self
        self.counts: Counts = Counts({}, list_counted_values({}), "", 0.0, 0, {})
        self.loads: list[Load] = []  # every Load started, its workers posting Parts here

    @contextmanager
    def while_posting(self) -> Iterator[None]:
        """On every exit: the workers stopped while post() still takes their last Parts, which are
        never taken."""
        try:
            yield
        finally:
            for load in self.loads:
                load.stop()
            for push in self.current_events:
                if isinstance(push.data, (Part, RamPart, ChannelPart)):
                    push.cancel()

    def handlers(self) -> dict:
        return {
            Tick:       self.skip_tick,
            Part:        self.dispatch_to_pass,
            SetRam:      self.switch_ram,
            SetChannels: self.switch_channels,
            SetNoteCounts: self.store_note_counts,
            Subscribe:   self.add_subscriber,
            Unsubscribe: self.remove_subscriber,
            Where:       self.post_position,
            Histogram:   self.post_buckets,
            Flush:       self.post_flushed,
        }

    def state_generator(self) -> Generator[Any, Any, Any]:
        """The store is read once the thread is up: its reading grows with the journal, a thread's
        start has a limit. Until then counts is empty, as a page's is."""
        self.post(self, ReadStore())
        _, event = yield "STARTING"
        if type(event) is PollerShutdown:
            return
        assert type(event) is ReadStore, f"JournalCensus: {event!r} before its own first event"

        self.subscribers: dict[object, EventQueueThread] = {}
        with self.channels_db.reading() as db:
            self.note_counts: dict[int, int] = db.count_notes()
            self.waiting_counts: dict[int, int] = db.count_waiting_notes()
        self.boot: str = read_boot_id()
        forward = journal.Reader(MERGE_FLAGS)
        forward.seek_tail()
        start_us = forward._get_realtime() if forward._previous() else 0  # the follower stands on the last line
        self.machines: set[str] = forward.query_unique("_HOSTNAME")
        self.oldest_us: int = read_oldest_us()
        self.file_ids: set[tuple[int, int]] = read_file_ids()
        self.files_due: bool = False  # files came or went, not taken in yet
        files = {}
        if start_us:
            files = {
                path: min(read_last_time(path), start_us)
                for path in list_journal_files()
            }
        with self.channels_db.writing() as db:
            gone = db.drop_files({
                file.key
                for file in read_journal_files()
            })
        self.counted: Frontiers = Frontiers(files, self.oldest_us, start_us)

        self.published: int = 0  # self.lines at the last publish
        self.published_at: float = 0.0
        routes = self.handlers()
        follow = self.follow_appended_lines(forward)
        try:
            with (
                RamFill(
                    self,
                    self.thread_state,
                    self.index,
                    self.loads,
                    self.oldest_us,
                    start_us,
                    not self.counted.done
                ) as self.ram_fill,
                ChannelCounter(
                    self,
                    self.thread_state,
                    self.channels_db,
                    self.loads,
                    self.counted,
                    gone
                ) as self.channel_count,
            ):
                self.tally: Counter = self.channel_count.fresh.scopes.compose_tally()  # the saved counts'
                self.names: FieldTally = self.channel_count.names
                self.values: dict[str, frozenset[str]] = list_counted_values(self.tally)
                self.values_keys: int = len(self.tally)  # as self.values was listed
                self.lines: int = self.channel_count.fresh.scopes.count_lines()  # and those counted since
                self.from_store: bool = self.channel_count.from_store
                self.counts = self.compose_counts()
                load = CountLoad(
                    files,
                    start_us,
                    lambda part: self.post(self, part),
                    self.channel_count.files_walk,
                    self.channel_count.counted_to
                )
                self.loads.append(load)
                self.pass_walk: ChannelWalk = self.channel_count.files_walk
                with (
                    CountPass(
                        self,
                        self.thread_state,
                        self.counted,
                        load,
                        self.ram_fill,
                        self.tally,
                        self.names
                    ) as self.count_pass,
                    self.watch_gen(forward.fileno(), follow, label="census-follow"),
                    self.events.set_interval(TICK_S, Tick()),
                ):
                    try:
                        while True:
                            src, event = yield "COUNTING" if not self.counted.done else "FOLLOWING"
                            if type(event) is PollerShutdown:
                                return
                            if type(event) is StateExit:
                                raise event  # a machine crashed
                            assert type(event) in routes, f"JournalCensus: unhandled {event!r} from {src!r}"
                            routes[type(event)](src, event)
                            if self.files_due and self.channel_count.state is ChannelsCounted:
                                self.take_file_changes()
                            self.publish_counts()
                            self.channel_count.store_due_lines(STORE_S)
                    finally:
                        if self.counted.done:
                            self.channel_count.store_due_lines(0.0)
        finally:
            forward.close()

    def compose_counts(self) -> Counts:
        if len(self.tally) != self.values_keys:  # a new key may carry a new value
            fresh = list_counted_values(islice(self.tally, self.values_keys, None))  # a dict keeps its new keys last
            self.values = {field: self.values[field] | members for field, members in fresh.items()}
            self.values_keys = len(self.tally)
        fields = {
            name: FieldCount(lines, self.names.examples[name])
            for name, lines in self.names.lines.items()
        }
        channels = self.channel_count.compose_channel_counts()
        scopes = self.channel_count.compose_channel_scopes()
        return Counts(
            dict(self.tally),
            self.values,
            self.boot,
            self.counted.progress,
            self.oldest_us,
            fields,
            channels,
            self.channel_count.channels,
            scopes,
            self.note_counts,
            frozenset(self.machines),
            self.from_store,
            self.channel_count.archived,
            self.waiting_counts
        )

    def take_file_changes(self) -> None:
        """Between two counts: what a file counted to is whole then. A gone file's lines go out of
        every count."""
        self.files_due = False
        with self.channels_db.writing() as db:
            gone = db.drop_files({
                file.key
                for file in read_journal_files()
            })
        if gone.files:
            subtract_counts(self.tally, gone.scopes.compose_tally())
            self.names.subtract_tally(gone.names)
            self.values, self.values_keys = list_counted_values(self.tally), len(self.tally)
            self.lines -= gone.scopes.count_lines()
            log.info(f"{len(gone.files)} files dropped by journald: {gone.scopes.count_lines():,} lines taken out")
        self.channel_count.dispatch(self, FilesChanged(gone))

    def publish_counts(self) -> None:
        now = time.monotonic()
        due = now - self.published_at >= PUBLISH_S
        notes_changed = (self.note_counts, self.waiting_counts) != (self.counts.note_counts, self.counts.waiting_counts)
        changed = self.lines != self.published or notes_changed
        if due and (self.channel_count.unpublished or changed):
            self.channel_count.unpublished = False
            self.published, self.published_at = self.lines, now
            self.counts = self.compose_counts()
            for ninja, receiver in self.subscribers.items():
                receiver.post(self, self.counts, to_obj=ninja)

    def skip_tick(self, src: object, event: Tick) -> None:
        pass  # the publish is its work

    def dispatch_to_pass(self, src: object, event: Part) -> None:
        self.lines += event.lines
        self.count_pass.dispatch(src, event)
        self.channel_count.dispatch(src, ChannelPart(self.pass_walk, event))

    def switch_ram(self, src: object, event: SetRam) -> None:
        self.ram_fill.dispatch(src, event)

    def switch_channels(self, src: object, event: SetChannels) -> None:
        self.channel_count.dispatch(src, event)

    def store_note_counts(self, src: object, event: SetNoteCounts) -> None:
        self.note_counts, self.waiting_counts = event.note_counts, event.waiting_counts

    def add_subscriber(self, src: object, event: Subscribe) -> None:
        self.subscribers[src] = event.receiver
        event.receiver.post(self, self.compose_counts(), to_obj=src)

    def remove_subscriber(self, src: object, event: Unsubscribe) -> None:
        del self.subscribers[src]

    def post_position(self, src: object, event: Where) -> None:
        minutes = self.channel_count.read_channel_minutes(event.channel_id)
        before, total = minutes.count_lines_before(event.boot, event.priorities, event.ts_us // 60_000_000)
        event.receiver.post(self, Position(before, total), to_obj=src)

    def post_buckets(self, src: object, event: Histogram) -> None:
        minutes = self.channel_count.read_channel_minutes(event.channel_id)
        event.receiver.post(self, bucket_histogram(minutes, event), to_obj=src)

    def post_flushed(self, src: object, event: Flush) -> None:
        event.reply_to.post(self, Flushed())

    def watch_file_ids(self) -> None:
        """A rotation adds a file under a new id: the renamed one keeps its own."""
        ids, self.file_ids = self.file_ids, read_file_ids()
        self.files_due = self.files_due or ids != self.file_ids

    def follow_appended_lines(self, reader: journal.Reader) -> Generator:
        while True:
            yield
            change = reader.process()
            if change == journal.INVALIDATE:
                self.watch_file_ids()
            if change != journal.NOP:
                while reader._next():
                    fields, us = count_entry(reader, self.tally)
                    self.lines += 1
                    self.names.count_line(fields)
                    if "_HOSTNAME" in fields:
                        self.machines.add(decode_field(fields["_HOSTNAME"]))
                    self.channel_count.count_appended_line(fields, reader._get_cursor(), us)
                    self.ram_fill.dispatch(self, AppendedLine(read_message(fields), us))
            self.ram_fill.dispatch(self, AppendedBatch())
