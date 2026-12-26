# SPDX-License-Identifier: AGPL-3.0-only
"""line_tally.py — lines counted by boot, priority and source field, and per minute.

SCOPE    the (channel, priority) pairs of a line: every channel it is in, the built-in ones too, with
         the priority it has there: a channel's markers give their own. The lines of one scope are
         one LineTally, so a line is counted once however many channels hold it.
"""

from __future__ import annotations

from collections import Counter
from typing import Iterator

from journalist.source import SOURCE_FIELDS, Priorities

Key = tuple[str, int, str, str]  # boot id hex, priority, field, value
Minutes = dict[tuple[str, int], Counter]  # (boot, priority) -> lines per minute since the epoch
LineScope = frozenset[tuple[int, int]]  # (channel, priority)


def decode_field(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")


def count_fields(fields: dict, tally: Counter) -> tuple[str, int]:
    """One line into the tally; its boot and priority. An absent field is a None: no PRIORITY
    counts as 7, no _BOOT_ID as boot ""."""
    boot = decode_field(fields.get("_BOOT_ID", b""))
    priority = int(fields.get("PRIORITY", b"7"))
    tally[(boot, priority, "", "")] += 1
    for name in SOURCE_FIELDS:
        if (raw := fields.get(name)) is not None:
            tally[(boot, priority, name, decode_field(raw))] += 1
    return boot, priority


def subtract_counts(counts: Counter, others: Counter) -> None:
    """A key no line is left of goes: what is listed is what the journal has."""
    counts.subtract(others)
    for key in others:
        assert counts[key] >= 0, f"{key!r}: {counts[key]}, more lines taken out than were counted"
        if not counts[key]:
            del counts[key]


class LineTally:
    """The lines of one LineScope."""

    def __init__(self):
        self.tally: Counter = Counter()
        self.minutes: Minutes = {}

    def add_tally(self, other: LineTally) -> None:
        self.tally.update(other.tally)
        for key, per_minute in other.minutes.items():
            self.minutes.setdefault(key, Counter()).update(per_minute)

    def subtract_tally(self, other: LineTally) -> None:
        subtract_counts(self.tally, other.tally)
        for key, per_minute in other.minutes.items():
            subtract_counts(self.minutes[key], per_minute)
            if not self.minutes[key]:
                del self.minutes[key]


class ChannelMinutes:
    """A channel's lines per minute and per hour, by boot and the priority they have in it.

    WHY hours  a position sums the hours before its own, then that hour's minutes: months of
               minutes are not summed for each new line.
    """

    def __init__(self):
        self.minutes: Minutes = {}
        self.hours: Minutes = {}

    def add_minutes(self, key: tuple[str, int], per_minute: dict[int, int]) -> None:
        minutes = self.minutes.setdefault(key, Counter())
        hours = self.hours.setdefault(key, Counter())
        for minute, n in per_minute.items():
            minutes[minute] += n
            hours[minute // 60] += n

    def find_first_minute(self, key: tuple[str, int]) -> int:
        hour = min(self.hours[key])
        return min(minute for minute in range(hour * 60, hour * 60 + 60) if minute in self.minutes[key])

    def find_last_minute(self, key: tuple[str, int]) -> int:
        hour = max(self.hours[key])
        return max(minute for minute in range(hour * 60, hour * 60 + 60) if minute in self.minutes[key])

    def list_runs(self, key: tuple[str, int], first: int, last: int) -> Iterator[tuple[int, int]]:
        """(minute, lines) from first to last: a whole hour under its first minute, an hour the
        span cuts minute by minute."""
        per_minute = self.minutes[key]
        for hour, n in self.hours[key].items():
            begin = hour * 60
            if first <= begin and begin + 59 <= last:
                yield begin, n
            elif begin <= last and first <= begin + 59:
                yield from (
                    (minute, per_minute[minute])
                    for minute in range(max(begin, first), min(begin + 59, last) + 1)
                    if minute in per_minute
                )

    def count_lines_before(self, boot: str, priorities: Priorities, minute: int) -> tuple[int, int]:
        """(the lines before the minute, all of them); boot "": every boot."""
        before = total = 0
        for key, per_hour in self.hours.items():
            if (boot and key[0] != boot) or key[1] not in priorities:
                continue
            per_minute = self.minutes[key]
            total += sum(per_hour.values())
            before += sum(n for hour, n in per_hour.items() if hour < minute // 60)
            before += sum(per_minute.get(m, 0) for m in range(minute // 60 * 60, minute))
        return before, total


class ScopeTallies:
    """A LineTally per LineScope."""

    def __init__(self):
        self.by_scope: dict[LineScope, LineTally] = {}
        self.channel_minutes: dict[int, ChannelMinutes] = {}  # of the channels asked for, kept up with every line

    def add_scope(self, scope: LineScope) -> LineTally:
        """Its LineTally, made at its first line."""
        if scope not in self.by_scope:
            self.by_scope[scope] = LineTally()
        return self.by_scope[scope]

    def count_line(self, scope: LineScope, fields: dict, us: int) -> None:
        lines = self.add_scope(scope)
        boot, own = count_fields(fields, lines.tally)
        minute = us // 60_000_000
        if (boot, own) not in lines.minutes:
            lines.minutes[(boot, own)] = Counter()
        lines.minutes[(boot, own)][minute] += 1
        for channel_id, priority in scope if self.channel_minutes else ():
            if channel_id in self.channel_minutes:
                self.channel_minutes[channel_id].add_minutes((boot, priority), {minute: 1})

    def add_tallies(self, other: ScopeTallies) -> None:
        for scope, lines in other.by_scope.items():
            self.add_scope(scope).add_tally(lines)
            for channel_id, priority in scope:
                if channel_id in self.channel_minutes:
                    for (boot, _), per_minute in lines.minutes.items():
                        self.channel_minutes[channel_id].add_minutes((boot, priority), per_minute)

    def subtract_tallies(self, other: ScopeTallies) -> None:
        for scope, lines in other.by_scope.items():
            self.by_scope[scope].subtract_tally(lines)
            if not self.by_scope[scope].tally:
                del self.by_scope[scope]
        self.channel_minutes = {}  # summed anew when asked for

    def compose_tally(self) -> Counter:
        """Every line's: each is in one scope."""
        tally = Counter()
        for lines in self.by_scope.values():
            tally.update(lines.tally)
        return tally

    def count_lines(self) -> int:
        return sum(
            n
            for lines in self.by_scope.values()
            for (_, _, field, _), n in lines.tally.items()
            if not field
        )

    def list_channel_tallies(self, channel_id: int) -> list[tuple[int, LineTally]]:
        """(the priority its lines have in the channel, the lines)."""
        return [
            (priority, lines)
            for scope, lines in self.by_scope.items()
            for number, priority in scope
            if number == channel_id
        ]

    def read_channel_minutes(self, channel_id: int) -> ChannelMinutes:
        """Summed at the first call; the lines counted after are added to it."""
        if channel_id not in self.channel_minutes:
            minutes = self.channel_minutes[channel_id] = ChannelMinutes()
            for priority, lines in self.list_channel_tallies(channel_id):
                for (boot, _), per_minute in lines.minutes.items():
                    minutes.add_minutes((boot, priority), per_minute)
        return self.channel_minutes[channel_id]
