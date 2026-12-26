# SPDX-License-Identifier: AGPL-3.0-only
"""channel_lines.py — which lines each channel has, as ranges of the journal's own line numbers.

NUMBER   a line's sequence number in its sequence: a cursor's s= and i=. Unique, rising in a
         sequence; a receiver of other machines' journals has several sequences.
RANGE    numbers start..end, each of them a line: a missing number ends it, so end - start + 1
         is its count of lines.
SNAPSHOT the ranges as they were stored: a line in them is not checked against the rules again.
WALK     every file read: each channel's lines anew, out of the snapshot where it has the line, by
         the rules where not. What the walk does not meet the journal has dropped: evicted.
SCOPES   every line read, counted by its LineScope: the filters' counts in a channel.
SIGNALS  (hour, level) -> its newest line in that hour, µs, of the last DAY_HOURS: two readings merge
         by the later. The channel's status now, and each past hour's own.
"""

from __future__ import annotations

from array import array
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable, Iterator

from journalist.line_tally import LineScope, ScopeTallies
from journalist.source import ALL_LINES, DEFAULT_CHANNEL, DEFAULT_LINES, GOOD_LEVEL, PRIORITY_NAMES, UNSORTED, Channel, ChannelMatcher, LevelMatcher, list_hiding_channels

MINUTE_US = 60_000_000
HOUR_US = 60 * MINUTE_US
DAY_HOURS = 24


ALARM_LEVELS = PRIORITY_NAMES[:5]  # emerg..warning
CALM_LEVELS = PRIORITY_NAMES[5:]


Signals = dict[tuple[int, str], int]


def list_count_terms(channels: Iterable[Channel]) -> dict[int, tuple]:
    """What a channel's counts are by: another value, and its lines are counted anew."""
    return {
        channel.id: (channel.rules, channel.markers, channel.mark_sorted, channel.level)
        for channel in channels
    }


def merge_signals(signals: Signals, others: Signals) -> None:
    for key, us in others.items():
        signals[key] = max(signals.get(key, 0), us)


def compose_status(signals: Signals, now_us: int) -> str:
    """The most severe level of the last DAY_HOURS. A good line ends the alarms before it, and a
    calm line after it leaves the channel good. "": no line."""
    newest: dict[str, int] = {}
    for (_, level), us in signals.items():
        newest[level] = max(newest.get(level, 0), us)

    day_us = now_us - DAY_HOURS * HOUR_US
    good_us = newest.get(GOOD_LEVEL, 0)
    for level in ALARM_LEVELS:
        if newest.get(level, 0) > max(day_us, good_us):
            return level
    if good_us > day_us:
        return GOOD_LEVEL
    return next((level for level in CALM_LEVELS if newest.get(level, 0) > day_us), "")


def compose_hour_levels(signals: Signals, now_us: int) -> tuple[str, ...]:
    """Each of the last DAY_HOURS hours, the current one last: its worst alarm, else good, else "".

    An alarm lasts into the hours after it until a good line; good lasts until an alarm. The hour
    an alarm came in keeps it, a good line later in that hour or not: history does not turn green.
    """
    by_hour: dict[int, dict[str, int]] = {}
    for (hour, level), us in signals.items():
        by_hour.setdefault(hour, {})[level] = us

    now_hour = now_us // HOUR_US
    lasting: set[str] = set()  # the alarms no good line has ended, or good alone
    hour_levels = []
    for hour in range(now_hour - DAY_HOURS + 1, now_hour + 1):
        lines = by_hour.get(hour, {})
        good_us = lines.get(GOOD_LEVEL, 0)
        before = {GOOD_LEVEL} if good_us else lasting
        alarms = {level for level in ALARM_LEVELS if level in lines}
        hour_levels.append(next(
            (level for level in (*ALARM_LEVELS, GOOD_LEVEL) if level in alarms | before),
            ""
        ))
        open_alarms = {level for level in alarms if lines[level] > good_us}
        lasting = (before - {GOOD_LEVEL}) | open_alarms if open_alarms else before
    return tuple(hour_levels)


def read_line_number(cursor: str) -> tuple[str, int]:
    """(its sequence, its number): "s=<32 hex>;i=<hex>;b=…"."""
    return cursor[2:34], int(cursor[37:cursor.index(";", 37)], 16)


class SequenceRanges:
    """One sequence's: sorted, apart by a missing number at the least."""

    def __init__(self, starts: Iterable[int] = (), ends: Iterable[int] = ()):
        self.starts: array = array("q", starts)
        self.ends: array = array("q", ends)

    def has_number(self, number: int) -> bool:
        at = bisect_right(self.starts, number) - 1
        return at >= 0 and number <= self.ends[at]

    def add_number(self, number: int) -> bool:
        """False: there already."""
        starts, ends = self.starts, self.ends
        at = bisect_right(starts, number)  # the range before is at - 1
        if at and number <= ends[at - 1]:
            return False
        joins_before = at > 0 and ends[at - 1] == number - 1
        joins_after = at < len(starts) and starts[at] == number + 1
        if joins_before and joins_after:
            ends[at - 1] = ends[at]
            del starts[at], ends[at]
        elif joins_before:
            ends[at - 1] = number
        elif joins_after:
            starts[at] = number
        else:
            starts.insert(at, number)
            ends.insert(at, number)
        return True

    def list_ranges_from(self, number: int) -> list[tuple[int, int]]:
        """From the range that holds or follows the number."""
        at = bisect_left(self.ends, number)
        return list(zip(self.starts[at:], self.ends[at:]))


class LineRanges:
    """A set of lines."""

    def __init__(self):
        self.by_sequence: dict[str, SequenceRanges] = {}

    @classmethod
    def from_ranges(cls, ranges: Iterable[tuple[str, int, int]]) -> LineRanges:
        """In any order, overlapping or not."""
        by_sequence: dict[str, list[tuple[int, int]]] = {}
        for sequence, start, end in ranges:
            by_sequence.setdefault(sequence, []).append((start, end))

        lines = cls()
        for sequence, pairs in by_sequence.items():
            pairs.sort()
            starts, ends = [], []
            for start, end in pairs:
                if ends and start <= ends[-1] + 1:
                    ends[-1] = max(ends[-1], end)
                else:
                    starts.append(start)
                    ends.append(end)
            lines.by_sequence[sequence] = SequenceRanges(starts, ends)
        return lines

    def __iter__(self) -> Iterator[tuple[str, int, int]]:
        for sequence, ranges in self.by_sequence.items():
            for start, end in zip(ranges.starts, ranges.ends):
                yield sequence, start, end

    def count_lines(self) -> int:
        return sum(
            sum(ranges.ends) - sum(ranges.starts) + len(ranges.starts)
            for ranges in self.by_sequence.values()
        )

    def has_line(self, sequence: str, number: int) -> bool:
        ranges = self.by_sequence.get(sequence)
        return ranges is not None and ranges.has_number(number)

    def add_line(self, sequence: str, number: int) -> bool:
        """False: there already."""
        if sequence not in self.by_sequence:
            self.by_sequence[sequence] = SequenceRanges()
        return self.by_sequence[sequence].add_number(number)

    def copy_ranges(self) -> LineRanges:
        lines = LineRanges()
        for sequence, ranges in self.by_sequence.items():
            lines.by_sequence[sequence] = SequenceRanges(ranges.starts, ranges.ends)
        return lines

    def intersect_lines(self, other: LineRanges) -> LineRanges:
        """The set with fewer ranges is walked, the other one looked up."""
        lines = LineRanges()
        for sequence in self.by_sequence.keys() & other.by_sequence.keys():
            few, many = sorted(
                (self.by_sequence[sequence], other.by_sequence[sequence]),
                key=lambda ranges: len(ranges.starts)
            )
            shared = SequenceRanges()
            for start, end in zip(few.starts, few.ends):
                at = bisect_left(many.ends, start)
                while at < len(many.starts) and many.starts[at] <= end:
                    shared.starts.append(max(start, many.starts[at]))
                    shared.ends.append(min(end, many.ends[at]))
                    at += 1
            if shared.starts:
                lines.by_sequence[sequence] = shared
        return lines

    def subtract_lines(self, other: LineRanges) -> LineRanges:
        lines = LineRanges()
        for sequence, ranges in self.by_sequence.items():
            drops = other.by_sequence.get(sequence, SequenceRanges())
            rest = SequenceRanges()
            for start, end in zip(ranges.starts, ranges.ends):
                at = bisect_left(drops.ends, start)
                while at < len(drops.starts) and drops.starts[at] <= end:
                    if start < drops.starts[at]:
                        rest.starts.append(start)
                        rest.ends.append(drops.starts[at] - 1)
                    start = drops.ends[at] + 1
                    at += 1
                if start <= end:
                    rest.starts.append(start)
                    rest.ends.append(end)
            if rest.starts:
                lines.by_sequence[sequence] = rest
        return lines


def unite_lines(sets: Iterable[LineRanges]) -> LineRanges:
    return LineRanges.from_ranges(
        each
        for lines in sets
        for each in lines
    )


class LineRuns:
    """A worker's lines as it reads them, mostly downwards; ranges once it is done."""

    def __init__(self):
        self.runs: list[list] = []  # [sequence, start, end]

    def add_line(self, sequence: str, number: int) -> None:
        if self.runs:
            run = self.runs[-1]
            if number == run[1] - 1 and sequence == run[0]:
                run[1] = number
                return
        self.runs.append([sequence, number, number])

    def compose_ranges(self) -> LineRanges:
        return LineRanges.from_ranges(self.runs)


@dataclass(frozen=True)
class ChannelSnapshot:
    """A channel's lines by the rules it had."""
    channel: Channel
    lines: LineRanges
    last_us: int


@dataclass(frozen=True)
class LinesSnapshot:
    """all_lines: every line checked against the rules. partial: the channels not whole, the lines they are
    known to have: a restored one's, up to its archive. Never changed: the workers read it."""
    all_lines: LineRanges = field(default_factory=LineRanges)
    by_channel: dict[int, ChannelSnapshot] = field(default_factory=dict)
    partial: dict[int, ChannelSnapshot] = field(default_factory=dict)


@dataclass
class PartTally:
    """A channel's share of a Part."""
    lines: LineRanges
    last_us: int = 0
    signals: Signals = field(default_factory=dict)


class ScopeMatcher:
    """Every channel a line is in, once the rules' are known, and the line's level in each."""

    def __init__(self, channels: tuple[Channel, ...], built_ins: tuple[int, ...] = (UNSORTED, DEFAULT_LINES)):
        self.channel_ids: set[int] = {channel.id for channel in channels}
        self.levels: LevelMatcher = LevelMatcher(channels)
        self.hiding: dict[int, set[int]] = {
            channel_id: {channel.id for channel in list_hiding_channels(channel_id, channels)}
            for channel_id in built_ins
        }

    def read_line_levels(self, line_channels: set[int], raw: dict) -> dict[int, str]:
        return {channel_id: self.levels.read_line_level(channel_id, raw) for channel_id in line_channels}

    def compose_line_scope(self, levels: dict[int, str], raw: dict) -> LineScope:
        """A good line has the priority it was logged with."""
        own = int(raw.get("PRIORITY", b"7"))
        scope = {
            (channel_id, own if level == GOOD_LEVEL else PRIORITY_NAMES.index(level))
            for channel_id, level in levels.items()
        }
        return self.add_built_ins(scope, own)

    def add_built_ins(self, scope: set[tuple[int, int]], own: int) -> LineScope:
        """scope: the channels' alone; own: the priority the line was logged with."""
        line_channels = {channel_id for channel_id, _ in scope}
        built_ins = {
            (channel_id, own)
            for channel_id, hiding in self.hiding.items()
            if hiding.isdisjoint(line_channels)
        }
        return frozenset(scope | built_ins | {(ALL_LINES, own)})

    def narrow_scope(self, scope: LineScope) -> LineScope:
        """As its lines would be counted with these channels alone, each of them known to it."""
        own = dict(scope)[ALL_LINES]
        channel_pairs = {pair for pair in scope if pair[0] in self.channel_ids}
        return self.add_built_ins(channel_pairs, own)


class ChannelWalk:
    """What the workers of one reading of the files need; never changed.

    LAST_NUMBERS the follower's last line of each sequence: a later one is the follower's.
    """

    def __init__(self, channels: tuple[Channel, ...], snapshot: LinesSnapshot, last_numbers: dict[str, int], now_us: int):
        self.channels: tuple[Channel, ...] = channels
        self.last_numbers: dict[str, int] = last_numbers
        self.all_lines: LineRanges = snapshot.all_lines
        self.snapshots: dict[int, ChannelSnapshot] = {
            channel.id: snapshot.by_channel[channel.id]
            for channel in channels
            if channel.id in snapshot.by_channel and snapshot.by_channel[channel.id].channel.rules == channel.rules
        }
        self.matcher: ChannelMatcher = ChannelMatcher(channels)
        self.scope_matcher: ScopeMatcher = ScopeMatcher(channels)
        self.signals_us: int = now_us - DAY_HOURS * HOUR_US
        self.uncounted: ChannelMatcher = ChannelMatcher(tuple(
            channel
            for channel in channels
            if channel.id not in self.snapshots
        ))


class PartChannels:
    """A worker's channel lines since its last Part."""

    def __init__(self, walk: ChannelWalk):
        self.walk: ChannelWalk = walk
        self.runs: LineRuns = LineRuns()
        self.matches: dict[int, LineRuns] = {channel.id: LineRuns() for channel in walk.channels}
        self.last_us: Counter = Counter()
        self.signals: dict[int, Signals] = {channel.id: {} for channel in walk.channels}
        self.scopes: ScopeTallies = ScopeTallies()

    def count_line(self, sequence: str, number: int, us: int, raw: dict) -> None:
        walk = self.walk
        self.runs.add_line(sequence, number)
        checked = walk.all_lines.has_line(sequence, number)
        matcher = walk.uncounted if checked else walk.matcher
        line_channels = {
            channel_id
            for channel_id, snapshot in walk.snapshots.items()
            if snapshot.lines.has_line(sequence, number)
        } if checked else set()
        for channel_id in matcher.list_line_channels(raw) if matcher.channels else ():
            self.matches[channel_id].add_line(sequence, number)
            self.last_us[channel_id] = max(self.last_us[channel_id], us)
            line_channels.add(channel_id)

        levels = walk.scope_matcher.read_line_levels(line_channels, raw)
        self.scopes.count_line(walk.scope_matcher.compose_line_scope(levels, raw), raw, us)
        if us > walk.signals_us:
            for channel_id, level in levels.items():
                merge_signals(self.signals[channel_id], {(us // HOUR_US, level): us})

    def compose_tallies(self) -> dict[int, PartTally]:
        every = self.runs.compose_ranges()
        tallies = {ALL_LINES: PartTally(every)}
        for channel in self.walk.channels:
            lines, last_us = self.matches[channel.id].compose_ranges(), self.last_us[channel.id]
            if (snapshot := self.walk.snapshots.get(channel.id)) is not None:
                lines = unite_lines((lines, snapshot.lines.intersect_lines(every)))
                last_us = max(last_us, snapshot.last_us)
            tallies[channel.id] = PartTally(lines, last_us=last_us, signals=self.signals[channel.id])
        for channel_id in (UNSORTED, DEFAULT_LINES):
            hiding = unite_lines(
                tallies[channel.id].lines
                for channel in list_hiding_channels(channel_id, self.walk.channels)
            )
            tallies[channel_id] = PartTally(every.subtract_lines(hiding))
        return tallies


class ChannelTally:
    """A channel's lines: which, how many since the owner last had it open, the last one, per minute."""

    def __init__(self, visit_us: int, lines: LineRanges, last_us: int):
        self.visit_us: int = visit_us
        self.lines: LineRanges = lines
        self.total: int = lines.count_lines()
        self.new: int = 0
        self.last_us: int = last_us
        self.minutes: Counter = Counter()  # since the epoch, those count_recent_lines read and later
        self.signals: Signals = {}
        self.unstored: dict[str, int] = {}  # sequence -> the first number added since the last store

    def count_line(self, sequence: str, number: int, us: int) -> None:
        if not self.lines.add_line(sequence, number):
            return
        self.total += 1
        self.new += us > self.visit_us
        self.last_us = max(self.last_us, us)
        self.minutes[us // MINUTE_US] += 1
        self.unstored[sequence] = min(self.unstored.get(sequence, number), number)

    def add_parts(self, parts: list[PartTally]) -> None:
        """Beside the follower's lines."""
        sets = [self.lines]
        sets += [part.lines for part in parts]
        self.lines = unite_lines(sets)
        self.total = self.lines.count_lines()
        for part in parts:
            self.last_us = max(self.last_us, part.last_us)
            merge_signals(self.signals, part.signals)
            for sequence, ranges in part.lines.by_sequence.items():
                self.unstored[sequence] = min(self.unstored.get(sequence, ranges.starts[0]), ranges.starts[0])
        if not self.total:
            self.last_us = 0  # a snapshot's, its line dropped by the journal

    def list_hour_lines(self, now_us: int) -> tuple[int, ...]:
        """In each of the last DAY_HOURS clock hours, the current one last."""
        hours = Counter()
        for minute, n in self.minutes.items():
            hours[minute // 60] += n
        now_hour = now_us // HOUR_US
        return tuple(hours[hour] for hour in range(now_hour - DAY_HOURS + 1, now_hour + 1))

    def count_day_lines(self, now_us: int) -> int:
        """Since DAY_HOURS back from now, its minute whole: list_hour_lines begins up to an hour later."""
        first_minute = (now_us - DAY_HOURS * HOUR_US) // MINUTE_US
        return sum(n for minute, n in self.minutes.items() if minute >= first_minute)

    def mark_visit(self, visit_us: int) -> None:
        self.visit_us, self.new = visit_us, 0


class ChannelTallies:
    """A ChannelTally per channel; under UNSORTED and DEFAULT_LINES the lines no channel they
    leave out matches, under ALL_LINES every one."""

    def __init__(self, channels: tuple[Channel, ...], snapshot: LinesSnapshot, built_ins: tuple[int, ...] = (UNSORTED, DEFAULT_LINES)):
        """Seeded with the snapshot. built_ins: those with every channel they leave out here."""
        self.channels: tuple[Channel, ...] = channels
        self.matcher: ChannelMatcher = ChannelMatcher(channels)
        self.scope_matcher: ScopeMatcher = ScopeMatcher(channels, built_ins)
        self.scopes: ScopeTallies = ScopeTallies()  # of the lines read, none of the snapshot's
        self.by_channel: dict[int, ChannelTally] = {ALL_LINES: ChannelTally(0, snapshot.all_lines.copy_ranges(), 0)}
        for channel in channels:
            each = (snapshot.partial | snapshot.by_channel).get(channel.id, NO_SNAPSHOT)
            self.by_channel[channel.id] = ChannelTally(channel.visit_us, each.lines.copy_ranges(), each.last_us)
        for channel_id in built_ins:
            self.by_channel[channel_id] = ChannelTally(0, self.find_built_in_lines(channel_id), 0)

    def find_built_in_lines(self, channel_id: int) -> LineRanges:
        hiding = unite_lines(
            self.by_channel[number].lines
            for number in self.scope_matcher.hiding[channel_id]
        )
        return self.by_channel[ALL_LINES].lines.subtract_lines(hiding)

    def settle_built_in_lines(self) -> None:
        """After a count that began with a partial channel: lines it was then found to have leave them."""
        for channel_id in self.scope_matcher.hiding:
            tally = self.by_channel[channel_id]
            tally.lines = self.find_built_in_lines(channel_id)
            tally.total = tally.lines.count_lines()

    def keep_channels(self, channels: tuple[Channel, ...]) -> ChannelTallies:
        """The same count with these channels alone, each of them in it: nothing is read."""
        tallies = ChannelTallies(channels, self.compose_snapshot())
        for scope, lines in self.scopes.by_scope.items():
            tallies.scopes.add_scope(tallies.scope_matcher.narrow_scope(scope)).add_tally(lines)
        for channel in channels:
            tallies.by_channel[channel.id].signals = self.by_channel[channel.id].signals
        for channel_id, tally in tallies.by_channel.items():
            tally.last_us = self.by_channel[channel_id].last_us
        return tallies

    def count_line(self, fields: dict, sequence: str, number: int, us: int) -> None:
        levels = self.scope_matcher.read_line_levels(self.matcher.list_line_channels(fields), fields)
        scope = self.scope_matcher.compose_line_scope(levels, fields)
        if not self.by_channel[ALL_LINES].lines.has_line(sequence, number):
            self.scopes.count_line(scope, fields, us)
        for channel_id, _ in scope:
            self.by_channel[channel_id].count_line(sequence, number, us)
        for channel_id, level in levels.items():
            merge_signals(self.by_channel[channel_id].signals, {(us // HOUR_US, level): us})

    def add_parts(self, parts: list[dict[int, PartTally]]) -> None:
        """Every Part of a walk over these channels."""
        for channel_id, tally in self.by_channel.items():
            tally.add_parts([part[channel_id] for part in parts])

    def count_recent_lines(self, now_us: int, visit_minutes: dict[int, int]) -> None:
        """Each channel's new lines and its last DAY_HOURS, from the scopes' minutes. visit_minutes:
        by channel, the lines of its visit's own minute that came after it."""
        first_minute = (now_us - DAY_HOURS * HOUR_US) // MINUTE_US
        for channel_id, tally in self.by_channel.items():
            tally.minutes, tally.new = Counter(), visit_minutes.get(channel_id, 0)
            visit_minute = tally.visit_us // 60_000_000 if tally.visit_us else -1
            for _, lines in self.scopes.list_channel_tallies(channel_id):
                for per_minute in lines.minutes.values():
                    tally.new += sum(n for minute, n in per_minute.items() if minute > visit_minute)
                    for minute, n in per_minute.items():
                        if minute >= first_minute:
                            tally.minutes[minute] += n

    def evict_lines(self, gone: LineRanges) -> Iterator[None]:
        """Lines the journal has no more; a pause after each channel."""
        for tally in self.by_channel.values():
            tally.lines = tally.lines.subtract_lines(gone)
            tally.total = tally.lines.count_lines()
            tally.last_us = tally.last_us if tally.total else 0
            yield

    def clear_unstored(self) -> None:
        for tally in self.by_channel.values():
            tally.unstored = {}

    def compose_snapshot(self) -> LinesSnapshot:
        return LinesSnapshot(
            self.by_channel[ALL_LINES].lines.copy_ranges(),
            {
                channel.id: ChannelSnapshot(
                    channel,
                    self.by_channel[channel.id].lines.copy_ranges(),
                    self.by_channel[channel.id].last_us
                )
                for channel in self.channels
            }
        )


NO_SNAPSHOT = ChannelSnapshot(DEFAULT_CHANNEL, LineRanges(), 0)
