# SPDX-License-Identifier: AGPL-3.0-only
"""source.py — JournalSource: the thread that reads the local journal for every ScrollNinja.

| request (posted by)             | reply (to the request's reply thread)          |
|---------------------------------|------------------------------------------------|
| Open(reply_to)    ScrollNinja   | —   opens a Reader and watches its inotify fd   |
| Head/Tail/Move    ScrollNinja   | Window                                          |
| Seek(t:<µs>|c:<cursor>|p:<µs>)  | Window around that line, focus= it; mark="1"    |
|                                 | unless p: (a position, not a pointer)           |
| Cancel()          ScrollNinja   | Cancelled, the read in progress dropped; none   |
|                                 | when its Window is already posted               |
| Close()           ScrollNinja   | —   closes that Reader                          |
| Entry(cursor, receiver)         | Entry with every field and the catalog text     |
| journal grows / rotates         | Appended, to every open ScrollNinja             |
| a read still scanning           | Progress(title, rate, swept and hits) every     |
|                                 | PROGRESS_S                                      |

THREAD  sd_journal handles are not thread-safe: every Reader is opened, read
        and closed on this thread only.
QUERY   a request's Query becomes the Reader's matches when it differs from
        the last one applied: OR within a field, AND across fields.
AREA    every Window carries area_from/area_to: the times AREA_WINDOWS windows
        before and after it, for a time cut that holds while the view moves.
RANGE   matches cannot say time either: Head and Tail seek to since/until,
        reading stops at either bound. Journal order is not strictly time
        order: a line stepped out of order across a bound ends the read there.
EXCLUDE matches cannot say NOT, nor search text: excluded and unmatched lines are
        skipped while a window is read. A read over many of them scans far, so
        it runs in STEP_S slices between the thread's other work.
PROGRESS where a read has been (ScanMeter), not a fraction: its end is not known
        ahead — a window ends where its rows fill.
RAM     with a RamIndex holding the time a search reads through (ram_index.py), the read
        jumps from a line it does not keep to the next line the index says the pattern
        may match, and tests that line as any other: what it shows is what the scan shows.
"""

from __future__ import annotations

import logging
import re
import time
from contextlib import ExitStack
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Callable, Generator

from systemd import journal

from gannet.eqtp import ITEM_BUDGET_S, EventQueueThread
from gannet.hsm import INITIAL_STATE, Engine, EventReceiver, Machine, State, Timer
from gannet.hsm.engine import ThreadHsmEngine
from gannet.io_types import StateExit
from gannet.thread import PollerShutdown
from gannet.websocket.file_reply import PageClient
from gannet.websocket.server import Flush, Flushed
from gannet.vdom.server.scroll_ninja import WINDOW_SCREENS, Appended, Cancel, Cancelled, Close, Head, Line, Move, Open, Progress, Seek, Tail, Window
from journalist.ram_index import RamIndex, SearchView

if TYPE_CHECKING:  # channels.py builds on this module
    from journalist.channels import ChannelsDB, LineJumps

log = logging.getLogger(__name__)

AREA_WINDOWS = 3
STEP_S = ITEM_BUDGET_S / 2  # one slice of a read, under the thread's item budget
PROGRESS_S = 0.25  # a long read reports its progress this often
MERGE_FLAGS = 0  # sd_journal_open with no LOCAL_ONLY: every machine's files, remote/ too, as journalctl --merge

PRIORITY_NAMES = (
    "emerg",
    "alert",
    "crit",
    "err",
    "warning",
    "notice",
    "info",
    "debug",
)
ALL_PRIORITIES = range(len(PRIORITY_NAMES))
Priorities = range | frozenset[int]  # prio=err: range(0, 4), it and above; level=err, level=info: {3, 6}, those alone

# the fields a source pick filters on, in the order the picker offers them
SOURCE_FIELDS = (
    "_SYSTEMD_UNIT",
    "SYSLOG_IDENTIFIER",
    "SYSLOG_FACILITY",
)

FACILITY_NAMES = {
    "0": "kern",
    "1": "user",
    "2": "mail",
    "3": "daemon",
    "4": "auth",
    "5": "syslog",
    "6": "lpr",
    "7": "news",
    "8": "uucp",
    "9": "cron",
    "10": "authpriv",
    "11": "ftp",
    "12": "ntp",
    "13": "security",
    "14": "console",
    "15": "solaris-cron",
    "16": "local0",
    "17": "local1",
    "18": "local2",
    "19": "local3",
    "20": "local4",
    "21": "local5",
    "22": "local6",
    "23": "local7",
}


@dataclass(frozen=True)
class Rule:
    """A channel's rule: every term given has to match, each as the Query's of its name."""
    priorities: Priorities
    picks: frozenset[tuple[str, str]]
    excludes: frozenset[tuple[str, str]]
    greps: tuple[str, ...]
    grep_regex: bool
    match_all: bool


EVERY_LINE = Rule(
    priorities=ALL_PRIORITIES,
    picks=frozenset(),
    excludes=frozenset(),
    greps=(),
    grep_regex=False,
    match_all=False
)
GOOD_LEVEL = "good"
MARKER_LEVELS = (GOOD_LEVEL, *PRIORITY_NAMES)


@dataclass(frozen=True)
class Marker:
    """A line its rule matches is of this level."""
    level: str
    rule: Rule


@dataclass(frozen=True)
class Channel:
    """A saved view: its settings, which the URL's replace, and its rules, which the URL's
    filter narrows. A line is in it when any rule matches."""
    id: int
    title: str
    level: str
    checked: bool
    this_boot: bool
    since_us: int  # 0: no bound; a relative one counted from the channel's read
    visit_us: int  # the owner last had it open in a page; 0: never
    mark_sorted: bool  # its lines leave Unsorted; False: it only observes
    columns: tuple[str, ...]  # view.md's; () the default line
    rules: tuple[Rule, ...]
    since: str = ""  # as its settings have it: -24h stays -24h
    markers: tuple[Marker, ...] = ()  # the first that matches a line gives its level
    exclude_rules: tuple[Rule, ...] = ()  # a built-in one's: a line any of them matches is not in it
    archived_us: int = 0  # when the owner archived it: no rule of it runs and no line is counted; 0: active


ALL_LINES = 0  # channel=all, and in channel_lines beside the channels' numbers: every line
UNSORTED = -1  # channel=unsorted: the lines no mark_sorted channel matches
DEFAULT_LINES = -2  # no channel=: every line but the noise channels', mark_sorted or not
NOISE_LEVEL = "noise"
_BUILT_IN = Channel(id=ALL_LINES, title="All", level="", checked=True, this_boot=False, since_us=0, visit_us=0, mark_sorted=False, columns=(), rules=())
DEFAULT_CHANNEL = replace(_BUILT_IN, id=DEFAULT_LINES, title="Default")
BUILT_IN_CHANNELS = {
    "all": _BUILT_IN,
    "default": DEFAULT_CHANNEL,
    "unsorted": replace(_BUILT_IN, id=UNSORTED, title="Unsorted"),
}
BUILT_IN_NAMES = {
    channel.id: name
    for name, channel in BUILT_IN_CHANNELS.items()
}


def list_hiding_channels(channel_id: int, channels: tuple[Channel, ...]) -> tuple[Channel, ...]:
    """Those whose lines the built-in channel leaves out: none for All, whatever the others are."""
    return {
        ALL_LINES: (),
        UNSORTED: tuple(channel for channel in channels if channel.mark_sorted),
        DEFAULT_LINES: tuple(channel for channel in channels if channel.level == NOISE_LEVEL),
    }[channel_id]


def compose_built_in_channel(channel_id: int, channels: tuple[Channel, ...]) -> Channel:
    return replace(
        BUILT_IN_CHANNELS[BUILT_IN_NAMES[channel_id]],
        exclude_rules=tuple(
            rule
            for channel in list_hiding_channels(channel_id, channels)
            for rule in channel.rules
        )
    )


def read_channel_id(name: str) -> int:
    """Of a name as channel= has it."""
    return BUILT_IN_CHANNELS[name].id if name in BUILT_IN_CHANNELS else int(name)


def compose_channel_name(channel_id: int) -> str:
    """As channel= has it."""
    return BUILT_IN_NAMES.get(channel_id, str(channel_id))


@dataclass(frozen=True)
class Query:
    """(field, value) pairs, SOURCE_FIELDS or any journal field: picks match only while filtered."""
    priorities: Priorities
    this_boot: bool
    picks: frozenset[tuple[str, str]]
    excludes: frozenset[tuple[str, str]]
    filtered: bool
    since_us: int  # 0: no bound
    until_us: int  # 0: no bound
    greps: tuple[str, ...]  # () none; searched in MESSAGE, case-insensitive, a line any one finds
    grep_regex: bool  # each grep is a regex, else plain text
    match_all: bool = False  # a line every grep finds, not any one
    channel: Channel = DEFAULT_CHANNEL


@dataclass(frozen=True)
class EntryField:
    """A line's field in its detail; pickable: text is the whole value a pick matches."""
    name: str
    text: str
    pickable: bool


@dataclass(frozen=True)
class Entry:
    """fields: MESSAGE first, then the sender's fields, then journald's (_, __);
    empty when the line is gone (rotated out). catalog: what journalctl -x adds
    under the line, "" when it has none."""
    cursor: str
    receiver: EventQueueThread | None = None
    fields: tuple[EntryField, ...] = ()
    catalog: str = ""


ENTRY_VALUE_CHARS = 20_000  # one field shown in the detail; longer ones are cut, the cut said


def read_entry_fields(reader: journal.Reader, cursor: str) -> tuple[EntryField, ...]:
    """Data fields as the journal holds them (_get_all): get_next's conversions (_BOOT_ID a UUID)
    match nothing. Not pickable: the __ fields, a repeated field, a cut value, non-UTF-8."""
    reader.seek_cursor(cursor)
    entry = reader.get_next()
    if not entry or not reader.test_cursor(cursor):
        return ()
    raw = reader._get_all()
    rank = lambda name: (name != "MESSAGE", name.startswith("_"), name.startswith("__"), name)

    out = []
    for name in sorted(entry, key=rank):
        value = raw[name] if name in raw else entry[name]
        text = decode_field_value(value)
        pickable = isinstance(value, bytes) and text.encode() == value and len(text) <= ENTRY_VALUE_CHARS
        if len(text) > ENTRY_VALUE_CHARS:
            text = f"{text[:ENTRY_VALUE_CHARS]}… ({len(text) - ENTRY_VALUE_CHARS} more chars)"
        out.append(EntryField(name, text, pickable))
    return tuple(out)


def read_entry_catalog(reader: journal.Reader) -> str:
    """The explanation of the entry read_entry_fields just read, its @FIELD@s filled in.
    LookupError: no MESSAGE_ID (IndexError), no catalog entry for it (KeyError)."""
    try:
        return reader.get_catalog().strip()
    except LookupError:
        return ""


def list_priority_matches(priorities: Priorities) -> Priorities:
    """None with debug among them: a line without a PRIORITY counts as debug, and no match finds it."""
    return range(0) if ALL_PRIORITIES[-1] in priorities else priorities


def needs_priority_test(priorities: Priorities) -> bool:
    """debug among named levels: only the line's fields tell."""
    return priorities != ALL_PRIORITIES and not list_priority_matches(priorities)


def list_raising_markers(query: Query) -> tuple[Marker, ...]:
    """The channel's that may bring in a line whose own priority the query leaves out."""
    return tuple(
        marker
        for marker in query.channel.markers
        if marker.level != GOOD_LEVEL
        if query.priorities != ALL_PRIORITIES and PRIORITY_NAMES.index(marker.level) in query.priorities
    )


def apply_query(reader: journal.Reader, query: Query) -> None:
    """The Query's matches AND (a rule's OR the next one's). One rule of texts or excludes alone
    lets any line through: then no rule is matched here, and Steps tests them all. As for the
    priority where a marker may raise a line's."""
    reader.flush_matches()
    for priority in list_priority_matches(query.priorities) if not list_raising_markers(query) else ():
        reader.add_match(PRIORITY=str(priority))
    for field, value in query.picks if query.filtered else ():
        reader.add_match(**{field: value})
    if query.this_boot:
        reader.this_boot()

    if all(has_journal_match(rule) for rule in query.channel.rules):
        reader.add_conjunction()
        add_rule_matches(reader, query.channel.rules)


def has_journal_match(rule: Rule) -> bool:
    return bool(rule.picks or list_priority_matches(rule.priorities))


def add_rule_matches(reader: journal.Reader, rules: tuple[Rule, ...]) -> None:
    """Any one of the rules' picks and priorities."""
    for rule in rules:
        for priority in list_priority_matches(rule.priorities):
            reader.add_match(PRIORITY=str(priority))
        for field, value in rule.picks:
            reader.add_match(**{field: value})
        reader.add_disjunction()


def decode_field_value(value: object) -> str:
    """A field as python-systemd hands it: str, bytes when not UTF-8, a list when repeated."""
    match value:
        case str():
            return value
        case bytes():
            return value.decode("utf-8", "replace")
        case list():
            return " ".join(
                decode_field_value(item)
                for item in value
            )
    return str(value)


def read_entry_us(entry: dict) -> int:
    return round(entry["__REALTIME_TIMESTAMP"].timestamp() * 1_000_000)


ONE_LINE = str.maketrans({"\t": " ", "\r": " ", "\n": " ⏎ "})


def compose_line(entry: dict) -> Line:
    """ts is wall-clock µs since the epoch; the browser formats it in its own zone. msg is one
    line: a tab or CR a space, a line break " ⏎ "; the detail holds the message whole."""
    return Line(
        cursor=entry["__CURSOR"],
        attrs={
            "ts": str(read_entry_us(entry)),
            "prio": str(entry.get("PRIORITY", 7)),  # none is debug, as the filter and the census have it
            "host": decode_field_value(entry.get("_HOSTNAME", "")),
            "ident": decode_field_value(entry.get("SYSLOG_IDENTIFIER") or entry.get("_COMM", "")),
            "pid": decode_field_value(entry.get("_PID", "")),
            "unit": decode_field_value(entry.get("_SYSTEMD_UNIT", "")),
            "msg": decode_field_value(entry.get("MESSAGE", "")).translate(ONE_LINE),
        },
    )


SCAN_CHUNK = 200  # lines a step scans between two looks at the clock (~5 ms)
JUMP_AFTER_LINES = 20  # in a row outside the channel: a jump costs as much as hundreds of steps where the journal has many files
EDGE_LOOK = 20_000  # lines an at_head/at_end check scans before it answers "not at the edge"


def compile_grep_pattern(grep: str, regex: bool) -> re.Pattern:
    """Case-insensitive. A bad regex raises re.error: the Journalist checks before it queries."""
    return re.compile(grep if regex else re.escape(grep), re.IGNORECASE)


def compile_greps(terms: Query | Rule) -> tuple[re.Pattern, ...]:
    return tuple(
        compile_grep_pattern(grep, terms.grep_regex)
        for grep in terms.greps
    )


@dataclass(frozen=True)
class CandidatePlan:
    """Where a search may jump: every line the query keeps holds one of the patterns, or matches
    one of the pick_rules, which have no text. No pattern: no jumps."""
    patterns: tuple[re.Pattern, ...]
    pick_rules: tuple[Rule, ...]


def plan_candidates(query: Query) -> CandidatePlan:
    """The query's own greps, else the markers that raise a line to its priority beside the lines
    logged with it, else its channel's rules; a rule of excludes alone may keep any line."""
    if query.greps:
        return CandidatePlan(compile_greps(query), ())
    rules = query.channel.rules
    if raising := list_raising_markers(query):
        rules = (*(marker.rule for marker in raising), replace(EVERY_LINE, priorities=query.priorities))
    pick_rules = tuple(rule for rule in rules if not rule.greps)
    if not all(has_journal_match(rule) for rule in pick_rules):
        return CandidatePlan((), ())
    patterns = dict.fromkeys(
        pattern
        for rule in rules
        for pattern in compile_greps(rule)
    )
    return CandidatePlan(tuple(patterns), pick_rules)


NO_GAP = (0, 0)  # from 0 to 0: no time looked from is inside


class ChannelSearchView(SearchView):
    """A mixed channel's: the RAM index's candidates, and the journal's own for its pick rules,
    from a Reader matched on them alone.

    GAPS     each way, the last time looked from and the line found: none lies between, so a look
             from inside has the same line, no seek. Dropped when the journal changes.
    """

    def __init__(self, index: RamIndex, plan: CandidatePlan):
        super().__init__(index, plan.patterns)
        self.reader: journal.Reader = journal.Reader(MERGE_FLAGS)
        self.reader.fileno()  # process() sees rotated files from here on
        self.next_gap: tuple[int, int | None] = NO_GAP
        self.previous_gap: tuple[int, int | None] = NO_GAP
        add_rule_matches(self.reader, plan.pick_rules)

    def follow_journal(self) -> None:
        if self.reader.process() != journal.NOP:
            self.next_gap = self.previous_gap = NO_GAP

    def find_next_candidate(self, us: int) -> Generator[None, None, int | None]:
        text_us = yield from super().find_next_candidate(us)
        self.follow_journal()
        start, pick_us = self.next_gap
        if us < start or (pick_us is not None and us > pick_us):
            self.reader.seek_realtime(us)
            pick_us = self.reader._get_realtime() if self.reader._next() else None
            self.next_gap = (us, pick_us)
        return min(
            (each for each in (text_us, pick_us) if each is not None),
            default=None
        )

    def find_previous_candidate(self, us: int) -> Generator[None, None, int | None]:
        """Stepped back from the first match past us: a step back right after a seek lands in
        another file."""
        text_us = yield from super().find_previous_candidate(us)
        self.follow_journal()
        start, pick_us = self.previous_gap
        if us > start or (pick_us is not None and us < pick_us):
            self.reader.seek_realtime(us + 1)
            if not self.reader._next():
                self.reader.seek_tail()
            pick_us = self.reader._get_realtime() if self.reader._previous() else None
            self.previous_gap = (us, pick_us)
        return max(
            (each for each in (text_us, pick_us) if each is not None),
            default=None
        )

    def close(self) -> None:
        super().close()
        self.reader.close()


def needs_line_jumps(query: Query) -> bool:
    """A channel's lines by their numbers: where neither the journal's matches nor the query's own
    text finds them."""
    has_matches = all(has_journal_match(rule) for rule in query.channel.rules)
    return not query.greps and (bool(query.channel.exclude_rules) or not has_matches)


def open_search_view(index: RamIndex | None, plan: CandidatePlan) -> SearchView | None:
    if index is None or not plan.patterns:
        return None
    return ChannelSearchView(index, plan) if plan.pick_rules else SearchView(index, plan.patterns)


class ScanMeter:
    """Lines scanned, their span and hit times."""

    def __init__(self, search: SearchView | None = None, line_jumps: LineJumps | None = None):
        self.line_jumps: LineJumps | None = line_jumps
        self.search: SearchView | None = search if search is not None and search.index.on else None
        self.jumps: int = 0
        self.lines: int = 0
        self.started: float = time.monotonic()
        self.lo_us: int = 0
        self.hi_us: int = 0
        self.hits: set[int] = set()  # a look-ahead meets a line the window read keeps again

    def count_line(self, us: int) -> None:
        self.lo_us, self.hi_us = (min(self.lo_us, us), max(self.hi_us, us)) if self.lines else (us, us)
        self.lines += 1

    def record_hit(self, us: int) -> None:
        self.hits.add(us)

    def compose_note(self) -> str:
        rate = self.lines / max(time.monotonic() - self.started, 1e-6)
        ram = f" · {format_count(self.jumps)} RAM jumps" if self.jumps else ""
        return f"{format_count(rate)} lines/s · {format_count(self.lines)} scanned{ram} · {len(self.hits)} found"

    def list_context(self) -> tuple[tuple[str, str], ...]:
        """swept: "lo hi" µs; hits: µs each, ascending."""
        return (
            ("swept", f"{self.lo_us} {self.hi_us}"),
            ("hits", " ".join(map(str, sorted(self.hits)))),
        )


def compose_read_title(query: Query, ram: bool = False) -> str:
    """What a long read is doing, for the progress window's title bar: a search says
    whether RAM holds the lines or every one is read."""
    scope = "this boot" if query.this_boot else "all boots"
    if query.channel.id != DEFAULT_LINES:
        scope = f"channel {compose_channel_name(query.channel.id)}, {scope}"
    if not query.greps:
        return f"Reading the journal, {scope}"
    kind = " (regex)" if query.grep_regex else ""
    how = "RAM search" if ram else "Scan search"
    terms = (" and " if query.match_all else " or ").join(f"\u201c{grep}\u201d" for grep in query.greps)
    return f"{how} {terms}{kind} in {scope}"


def format_count(n: float) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e3 else f"{n:.0f}"


def read_raw_text(raw: dict, field: str) -> str | None:
    value = raw.get(field)
    return None if value is None else decode_field_value(value)


def list_raw_texts(raw: dict, field: str) -> tuple[str, ...]:
    """The field's values, each its own when the entry repeats it, as the journal's matches see them."""
    value = raw.get(field)
    if value is None:
        return ()
    return tuple(map(decode_field_value, value if isinstance(value, list) else (value,)))


def group_field_values(pairs: frozenset[tuple[str, str]]) -> dict[str, set[str]]:
    grouped: dict[str, set[str]] = {}
    for field, value in pairs:
        grouped.setdefault(field, set()).add(value)
    return grouped


class RuleMatcher:
    """A Rule tested on raw fields."""

    def __init__(self, rule: Rule):
        self.priorities: Priorities = rule.priorities
        self.picks: dict[str, set[str]] = group_field_values(rule.picks)
        self.excluded: dict[str, set[str]] = group_field_values(rule.excludes)
        self.greps: tuple[re.Pattern, ...] = compile_greps(rule)
        self.match_all: bool = rule.match_all

    def matches_line(self, raw: dict, message: str) -> bool:
        if int(raw.get("PRIORITY", b"7")) not in self.priorities:  # none is 7, as the census counts it
            return False
        for field, values in self.picks.items():
            if values.isdisjoint(list_raw_texts(raw, field)):
                return False
        for field, values in self.excluded.items():
            if not values.isdisjoint(list_raw_texts(raw, field)):
                return False
        return matches_greps(self.greps, self.match_all, message)


class LevelMatcher:
    """A line's level: the first matching marker's, else its priority."""

    def __init__(self, channels: tuple[Channel, ...]):
        self.markers: dict[int, list[tuple[str, RuleMatcher]]] = {
            channel.id: [
                (marker.level, RuleMatcher(marker.rule))
                for marker in channel.markers
            ]
            for channel in channels
        }

    def find_marker_level(self, channel_id: int, raw: dict) -> str:
        """"": no marker matches."""
        if markers := self.markers[channel_id]:
            message = read_raw_text(raw, "MESSAGE") or ""
            for level, matcher in markers:
                if matcher.matches_line(raw, message):
                    return level
        return ""

    def read_line_level(self, channel_id: int, raw: dict) -> str:
        return self.find_marker_level(channel_id, raw) or PRIORITY_NAMES[int(raw.get("PRIORITY", b"7"))]


class ChannelMatcher:
    """Which channels a line is in. A rule with a pick is tried only on the lines that carry one
    of its values: many channels cost a line one lookup a field."""

    def __init__(self, channels: tuple[Channel, ...]):
        self.channels: tuple[Channel, ...] = channels
        self.by_pick: dict[str, dict[str, list[tuple[int, RuleMatcher]]]] = {}
        self.unpicked: list[tuple[int, RuleMatcher]] = []
        for channel in channels:
            for rule in channel.rules:
                matcher = RuleMatcher(rule)
                if not matcher.picks:
                    self.unpicked.append((channel.id, matcher))
                    continue
                field = min(matcher.picks)
                for value in matcher.picks[field]:
                    self.by_pick.setdefault(field, {}).setdefault(value, []).append((channel.id, matcher))

    def list_line_channels(self, raw: dict) -> set[int]:
        candidates = self.unpicked + [
            candidate
            for field, by_value in self.by_pick.items()
            for text in list_raw_texts(raw, field)
            for candidate in by_value.get(text, ())
        ]
        if not candidates:
            return set()
        message = read_raw_text(raw, "MESSAGE") or ""
        return {
            channel_id
            for channel_id, matcher in candidates
            if matcher.matches_line(raw, message)
        }


def matches_greps(greps: tuple[re.Pattern, ...], match_all: bool, message: str) -> bool:
    finds = (
        grep.search(message)
        for grep in greps
    )
    return not greps or (all(finds) if match_all else any(finds))


class Steps:
    """Next and previous kept line within the range; generators pausing every SCAN_CHUNK lines."""

    def __init__(self, reader: journal.Reader, query: Query, meter: ScanMeter):
        self.reader: journal.Reader = reader
        self.meter: ScanMeter = meter
        self.since_us: int = query.since_us
        self.until_us: int = query.until_us
        self.greps: tuple[re.Pattern, ...] = compile_greps(query)
        self.match_all: bool = query.match_all
        self.rules: tuple[RuleMatcher, ...] = tuple(map(RuleMatcher, query.channel.rules))
        self.exclude_rules: tuple[RuleMatcher, ...] = tuple(map(RuleMatcher, query.channel.exclude_rules))
        self.jumps: LineJumps | None = meter.line_jumps
        self.search: SearchView | None = meter.search if plan_candidates(query).patterns else None
        self.floor: int = 0
        self.ceiling: int = 0  # the furthest jump each way: never back over it
        self.excluded: dict[str, set[str]] = group_field_values(query.excludes)
        self.channel_id: int = query.channel.id
        self.levels: LevelMatcher = LevelMatcher((query.channel,))
        self.priorities: Priorities = query.priorities
        tests_level = needs_priority_test(query.priorities) or (bool(query.channel.markers) and query.priorities != ALL_PRIORITIES)
        # else the reader's matches alone decide, and no field is read
        self.tests_fields: bool = bool(self.excluded or self.greps or self.exclude_rules or tests_level) or any(
            rule.excluded or rule.greps or needs_priority_test(rule.priorities)
            for rule in self.rules
        )

    def matches_query(self, raw: dict) -> bool:
        if any(
            read_raw_text(raw, field) in values
            for field, values in self.excluded.items()
        ):
            return False
        message = read_raw_text(raw, "MESSAGE") or ""
        if not matches_greps(self.greps, self.match_all, message):
            return False
        return self.read_line_priority(raw) in self.priorities and self.is_in_channel(raw, message)

    def is_in_channel(self, raw: dict, message: str) -> bool:
        if any(
            rule.matches_line(raw, message)
            for rule in self.exclude_rules
        ):
            return False
        return not self.rules or any(
            rule.matches_line(raw, message)
            for rule in self.rules
        )

    def read_line_priority(self, raw: dict) -> int:
        """In the channel: a marker's, but a good line's its own."""
        level = self.levels.find_marker_level(self.channel_id, raw)
        return int(raw.get("PRIORITY", b"7")) if level in ("", GOOD_LEVEL) else PRIORITY_NAMES.index(level)

    def convert_entry(self, raw: dict) -> dict:
        """The line as get_next() returns it, a line without fields included; its PRIORITY the one
        it has in the channel."""
        r = self.reader
        if self.levels.find_marker_level(self.channel_id, raw):
            raw["PRIORITY"] = str(self.read_line_priority(raw)).encode()
        raw["__REALTIME_TIMESTAMP"] = r._get_realtime()
        raw["__MONOTONIC_TIMESTAMP"] = r._get_monotonic()
        raw["__CURSOR"] = r._get_cursor()
        return r._convert_entry(raw)

    def scan_to_match(self, forward: bool, limit: int, convert: bool = True) -> Generator[None, None, dict | None]:
        """The next matching line; {} at the journal's end or past the time bound; None
        once `limit` lines went by without one (0: no limit). Raw fields are tested and
        only matching lines converted: get_next converts every field (~6k lines/s, ~40k here).
        convert False: its raw fields, the reader left on it."""
        move = self.reader._next if forward else self.reader._previous
        scanned = outside = 0
        while move():
            us = self.reader._get_realtime()
            self.meter.count_line(us)
            if (forward and self.until_us and us > self.until_us) or (not forward and self.since_us and us < self.since_us):
                return {}
            raw = self.reader._get_all()
            if self.matches_query(raw):
                self.meter.record_hit(us)
                return self.convert_entry(raw) if convert else raw
            scanned += 1
            if scanned == limit:
                return None
            if scanned % SCAN_CHUNK == 0:
                yield
            if self.jumps is not None:
                outside = 0 if self.is_in_channel(raw, read_raw_text(raw, "MESSAGE") or "") else outside + 1
                if outside >= JUMP_AFTER_LINES:
                    self.jump_to_line(forward, us)
            elif self.search is not None:
                yield from self.jump_to_candidate(forward, us)
        return {}

    def jump_to_line(self, forward: bool, us: int) -> None:
        """From a line at us outside the channel: to the next one inside. Stepped on where the
        jump would not lead on in time: a sequence of several machines' lines has times that step
        back, and a line would be read twice."""
        find = self.jumps.find_next_line if forward else self.jumps.find_previous_line
        cursor, target = find(self.reader._get_cursor())
        if not cursor:
            self.reader.seek_tail() if forward else self.reader.seek_head()
            return
        if forward and target > max(us, self.floor):
            self.floor = target
            self.reader.seek_cursor(cursor)
            self.meter.jumps += 1
        elif not forward and target < us and not (self.ceiling and target >= self.ceiling):
            self.ceiling = target
            self.reader.seek_cursor(cursor)
            # past it, and the loop's _previous() lands on it; the query's own matches may lack it
            past = self.reader._next()
            if past and self.reader._get_cursor() == cursor:
                past = self.reader._next()
            if not past:
                self.reader.seek_tail()
            self.meter.jumps += 1

    def jump_to_candidate(self, forward: bool, us: int) -> Generator[None, None, None]:
        """From a line at us not matching, inside what the index covers: on to the next
        candidate, or out of the covered time when there is none. A candidate at us itself:
        the lines sharing its time are stepped through, not jumped."""
        lo, hi = self.search.index.read_covered_span()
        if lo < us < hi:  # outside it the scan goes on line by line
            if forward:
                yield from self.jump_forward(us, hi)
            else:
                yield from self.jump_backward(us, lo)

    def jump_forward(self, us: int, hi: int) -> Generator[None, None, None]:
        candidate = yield from self.search.find_next_candidate(us)
        target = hi if candidate is None else candidate
        if target > max(us, self.floor):
            self.floor = target
            self.reader.seek_realtime(target)  # the loop's _next() lands on the first line at or after it
            self.meter.jumps += 1

    def jump_backward(self, us: int, lo: int) -> Generator[None, None, None]:
        candidate = yield from self.search.find_previous_candidate(us)
        target = lo if candidate is None else candidate
        if target < us and not (self.ceiling and target >= self.ceiling):
            self.ceiling = target
            # just past the last line at target; the loop's _previous() lands on it
            self.reader.seek_realtime(target + 1)
            if not self.reader._next():
                self.reader.seek_tail()
            self.meter.jumps += 1

    def skip_entries(self, forward: bool, n: int) -> Generator[None, None, dict]:
        """The n-th matching line on, or the last before the end; {} when none: only it is
        converted. With no exclude and no search every line matches and no field is read —
        a step and a count, ~6x faster than reading each."""
        r = self.reader
        move, back = (r._next, r._previous) if forward else (r._previous, r._next)
        if not self.tests_fields:
            moved = 0
            while moved < n and move():
                us = r._get_realtime()
                if (forward and self.until_us and us > self.until_us) or (not forward and self.since_us and us < self.since_us):
                    back()  # onto the last line inside the bound
                    break
                moved += 1
                if moved % SCAN_CHUNK == 0:
                    self.meter.count_line(us)
                    yield
            return self.convert_entry(r._get_all()) if moved else {}
        last = ""
        for _ in range(n):
            if not (yield from self.scan_to_match(forward, 0, convert=False)):
                break
            last = r._get_cursor()
        if not last:
            return {}
        r.seek_cursor(last)
        r._next()
        return self.convert_entry(r._get_all())

    def read_next_entry(self) -> Generator[None, None, dict]:
        return (yield from self.scan_to_match(True, 0))

    def read_previous_entry(self) -> Generator[None, None, dict]:
        return (yield from self.scan_to_match(False, 0))

    def has_further_entry(self, forward: bool) -> Generator[None, None, bool]:
        """Whether a matching line lies further on; past EDGE_LOOK lines it is assumed so,
        and a later refill looks again."""
        entry = yield from self.scan_to_match(forward, EDGE_LOOK)
        return entry is None or bool(entry)

    def seek_head(self) -> None:
        if self.since_us:
            self.reader.seek_realtime(self.since_us / 1_000_000)
        else:
            self.reader.seek_head()

    def seek_tail(self) -> None:
        """Just past the last line at or before until. After seek_realtime, get_previous
        lands in another journal file, thousands of seconds off; get_next lands right."""
        if not self.until_us:
            self.reader.seek_tail()
        else:
            self.reader.seek_realtime(self.until_us / 1_000_000)
            landed = self.reader.get_next()
            if not landed:
                self.reader.seek_tail()
            elif read_entry_us(landed) <= self.until_us:
                self.reader.get_next()


def read_entries(step: Callable[[], Generator], n: int) -> Generator[None, None, list[dict]]:
    out: list[dict] = []
    while len(out) < n and (entry := (yield from step())):
        out.append(entry)
    return out


def read_whole_window(reader: journal.Reader, request: Head | Tail | Move | Seek,
                      search: SearchView | None = None, line_jumps: LineJumps | None = None,
                      client: PageClient = PageClient()) -> Window:
    """The whole read at once: for callers that may block (a page server's worker, tests).
    ClientLeft: the client it is for closed its connection."""
    reading = read_window(reader, request, ScanMeter(search, line_jumps))
    while True:
        try:
            next(reading)
        except StopIteration as done:
            return done.value
        client.check_presence()


def read_window(reader: journal.Reader, request: Head | Tail | Move | Seek, meter: ScanMeter) -> Generator[None, None, Window]:
    """Every request seeks first: the Reader's position between requests means nothing."""
    steps = Steps(reader, request.query, meter)
    lines_window = yield from _WINDOW_READS[type(request)](steps, request)
    return (yield from add_area_context(reader, lines_window, request.rows))


def add_area_context(reader: journal.Reader, lines_window: Window, rows: int) -> Generator[None, None, Window]:
    """Pauses between its seeks: each looks into every journal file. Skips land on the journal's ends when short of them; excluded lines count as lines here."""
    lines = lines_window.lines
    if not lines:  # an empty window has no area around it
        return lines_window

    reader.seek_cursor(lines[0].cursor)
    reader.get_next()
    yield
    before = reader.get_previous(AREA_WINDOWS * rows)
    yield
    reader.seek_cursor(lines[-1].cursor)
    reader.get_next()
    yield
    after = reader.get_next(AREA_WINDOWS * rows)

    area_from = str(read_entry_us(before)) if before else lines[0].attrs["ts"]
    area_to = str(read_entry_us(after)) if after else lines[-1].attrs["ts"]
    return replace(
        lines_window,
        context=(
            ("area_from", area_from),
            ("area_to", area_to),
        )
    )


def read_tail_window(steps: Steps, request: Head | Tail | Move | Seek) -> Generator[None, None, Window]:
    """The last rows of the range; the request lends its query and rows."""
    steps.seek_tail()
    entries = yield from read_entries(steps.read_previous_entry, request.rows)
    at_head = len(entries) < request.rows or not (yield from steps.has_further_entry(False))
    return Window(tuple(map(compose_line, reversed(entries))), at_head=at_head, at_end=True)


def read_head_window(steps: Steps, request: Head) -> Generator[None, None, Window]:
    steps.seek_head()
    entries = yield from read_entries(steps.read_next_entry, request.rows)
    return (yield from complete_forward_window(steps, entries, request))


def read_move_window(steps: Steps, request: Move) -> Generator[None, None, Window]:
    steps.reader.seek_cursor(request.top)
    anchor = yield from steps.read_next_entry()
    if not anchor:
        return (yield from read_tail_window(steps, request))
    moved = yield from steps.skip_entries(request.delta > 0, abs(request.delta))
    return (yield from read_window_from(steps, moved or anchor, request))


def read_seek_window(steps: Steps, request: Seek) -> Generator[None, None, Window]:
    """The first matching line at or after the position; a screen above it opens the window."""
    kind, _, value = request.position.partition(":")
    match kind:
        case "t" | "p":
            steps.reader.seek_realtime(int(value) / 1_000_000)
        case "c":
            steps.reader.seek_cursor(value)
        case _:
            raise AssertionError(f"JournalSource: unknown seek position {request.position!r}")
    target = yield from steps.read_next_entry()
    if not target:
        return (yield from read_tail_window(steps, request))

    focus = target["__CURSOR"]
    above = Move(request.query, focus, -(request.rows // WINDOW_SCREENS), request.rows)
    around = yield from read_move_window(Steps(steps.reader, request.query, steps.meter), above)
    marked_cursor = "" if kind == "p" else focus  # p: is a position, not a pointer
    lines = tuple(
        mark_focus_line(line, marked_cursor)
        for line in around.lines
    )
    return replace(around, lines=lines, focus=focus)


def mark_focus_line(line: Line, cursor: str) -> Line:
    if line.cursor != cursor:
        return line
    attrs = {**line.attrs, "mark": "1"}
    return Line(line.cursor, attrs)


_WINDOW_READS = {
    Head: read_head_window,
    Tail: read_tail_window,
    Move: read_move_window,
    Seek: read_seek_window,
}


def read_window_from(steps: Steps, top: dict, request: Move) -> Generator[None, None, Window]:
    """Rows from `top` on. The reader is put on `top`: a skip that matched nothing leaves it
    past its bound, in any file."""
    steps.reader.seek_cursor(top["__CURSOR"])
    steps.reader._next()
    entries = [top] + (yield from read_entries(steps.read_next_entry, request.rows - 1))
    return (yield from complete_forward_window(steps, entries, request))


def complete_forward_window(steps: Steps, entries: list[dict], request: Head | Move) -> Generator[None, None, Window]:
    """Short of a full window, the tail's window is the result."""
    if len(entries) < request.rows:
        return (yield from read_tail_window(Steps(steps.reader, request.query, steps.meter), request))

    at_end = not (yield from steps.has_further_entry(True))
    steps.reader.seek_cursor(entries[0]["__CURSOR"])
    steps.reader.get_next()
    at_head = not (yield from steps.has_further_entry(False))
    return Window(tuple(map(compose_line, entries)), at_head=at_head, at_end=at_end)


@dataclass(frozen=True)
class LastTail:
    """The view's last Tail result: with the same query and size again, only the
    lines appended after `end` are read. end "": no tail read yet."""
    query: Any = None
    rows: int = 0
    end: str = ""
    window: Window = Window((), at_head=True, at_end=True)


def read_journal_end(steps: Steps) -> str:
    """The cursor of the journal's last line, whatever the query; "" when empty."""
    steps.reader.seek_tail()
    return steps.reader._get_cursor() if steps.reader._previous() else ""


def read_tail(reader: journal.Reader, request: Tail, last: LastTail, meter: ScanMeter) -> Generator[None, None, tuple[Window, LastTail]]:
    """A live tail (no end bound): the lines appended since `last` merged into its
    window, or the whole tail read when there is nothing to start from."""
    steps = Steps(reader, request.query, meter)
    end = read_journal_end(steps)
    yield
    if not (last.end and last.query == request.query and last.rows == request.rows):
        whole = yield from read_window(reader, request, meter)
        return whole, LastTail(request.query, request.rows, end, whole)

    reader.seek_cursor(last.end)
    reader._next()
    yield
    fresh = []
    while entry := (yield from steps.read_next_entry()):
        fresh.append(compose_line(entry))
    if not fresh:
        return last.window, replace(last, end=end)

    merged = last.window.lines + tuple(fresh)
    at_head = last.window.at_head and len(merged) <= request.rows
    tail = Window(merged[-request.rows:], at_head=at_head, at_end=True)
    tail = yield from add_area_context(reader, tail, request.rows)
    return tail, LastTail(request.query, request.rows, end, tail)


class SliceTimer(Timer):
    """The next slice of a view's read: after the thread's other work."""


# what a view has applied before its first request: equal to no request's Query
_UNAPPLIED_QUERY = Query(
    priorities=range(0),
    this_boot=False,
    picks=frozenset(),
    excludes=frozenset(),
    filtered=False,
    since_us=0,
    until_us=0,
    greps=(),
    grep_regex=False
)


class View(Machine):
    """A ScrollNinja's Reader, applied Query, follow watch, and its read: idle or reading."""

    CHART = lambda: {  # noqa: E731
        INITIAL_STATE: ViewOpen,
        ViewOpen: {
            INITIAL_STATE: ViewIdle,
            ViewIdle: {
                Head: (None, ViewReading),
                Tail: (None, ViewReading),
                Move: (None, ViewReading),
                Seek: (None, ViewReading),
                Cancel: None,
            },
            ViewReading: {
                INITIAL_STATE: SliceWait,
                Cancel: ViewIdle,
                SliceWait: {
                    SliceTimer: (SliceWait, ViewIdle),
                },
            },
        },
    }

    def __init__(self, engine: Engine, parent: EventReceiver, source: JournalSource, ninja: object,
                 receiver: EventQueueThread):
        super().__init__(engine, parent)
        self.source: JournalSource = source
        self.ninja: object = ninja
        self.receiver: EventQueueThread = receiver
        self.reader: journal.Reader  # in ViewOpen
        self.query: Query = _UNAPPLIED_QUERY
        self.search: SearchView | None = None  # the query's terms in RAM, while they stay
        self.line_jumps: LineJumps | None = None  # the channel's lines by number, while it stays
        self.last_tail: LastTail = LastTail()

    def watch_appends(self) -> Generator:
        while True:
            yield
            if self.reader.process() != journal.NOP:
                self.receiver.post(self.source, Appended(), to_obj=self.ninja)

    def renew_search(self, query: Query) -> None:
        if self.search is not None:
            self.search.close()
        self.search = open_search_view(self.source.index, plan_candidates(query))

    def renew_line_jumps(self, query: Query) -> None:
        if self.line_jumps is not None:
            self.line_jumps.close()
        self.line_jumps = None
        if self.source.channels_db is not None and needs_line_jumps(query):
            self.line_jumps = self.source.channels_db.open_line_jumps(query.channel)

    def read_requested_window(self, request: Head | Tail | Move | Seek) -> Generator[None, None, Window]:
        """A live tail reads only what was appended since the last one; any other
        request reads its window whole."""
        if isinstance(request, Tail) and not request.query.until_us:
            tail, self.last_tail = yield from read_tail(self.reader, request, self.last_tail, self.meter)
            return tail
        return (yield from read_window(self.reader, request, self.meter))

    def run_slice(self) -> bool:
        """Up to STEP_S of the read, the rest after the thread's other work; True once its
        Window is posted."""
        deadline = time.monotonic() + STEP_S
        while time.monotonic() < deadline:
            try:
                next(self.reading)
            except StopIteration as done:
                if self.query.greps:
                    self.log_search(done.value)
                self.receiver.post(self.source, done.value, to_obj=self.ninja)
                return True

        if time.monotonic() - self.reported >= PROGRESS_S:
            self.reported = time.monotonic()
            progress = Progress(None, self.title, self.meter.compose_note(), self.meter.list_context())
            self.receiver.post(self.source, progress, to_obj=self.ninja)
        return False

    def log_search(self, lines_window: Window) -> None:
        meter = self.meter
        how = f"RAM, {meter.jumps:,} jumps" if meter.search is not None else "scan"
        took_ms = (time.monotonic() - meter.started) * 1000
        log.info(f"search {self.query.greps!r} {type(self.request).__name__} ({how}): {len(lines_window.lines)} lines in "
                 f"{took_ms:,.0f} ms, {meter.lines:,} read")

    def start_read(self, request: Head | Tail | Move | Seek) -> None:
        if request.query != self.query:
            apply_query(self.reader, request.query)
            if plan_candidates(request.query) != plan_candidates(self.query):
                self.renew_search(request.query)
        if (request.query.channel, request.query.greps) != (self.query.channel, self.query.greps) or (
                self.line_jumps is None or not self.line_jumps.follow_store()):
            self.renew_line_jumps(request.query)
        self.query = request.query

        self.meter: ScanMeter = ScanMeter(self.search, self.line_jumps)
        self.request: Head | Tail | Move | Seek = request
        self.title: str = compose_read_title(request.query, ram=self.meter.search is not None)
        self.reported: float = time.monotonic()
        self.reading: Generator = self.read_requested_window(request)


class ViewTop(State, machine=View):
    def init(self, me: View):
        return ViewOpen


class ViewOpen(ViewTop):
    def init(self, me: View):
        return ViewIdle

    def entry(self, me: View):
        me.reader = journal.Reader(MERGE_FLAGS)
        stack = ExitStack()
        me.will[me.reader] = stack.close
        stack.callback(me.reader.close)
        stack.enter_context(me.source.watch_gen(me.reader.fileno(), me.watch_appends(), label="journal-follow"))

    def exit(self, me: View):
        if me.search is not None:
            me.search.close()
        if me.line_jumps is not None:
            me.line_jumps.close()
        me.will.pop(me.reader)()

    def fail_while_reading(self, me: View, src: object, request: Head | Tail | Move | Seek):
        assert False, f"a window request in {me.state.__name__}: {request!r}"

    on_Head = on_Tail = on_Move = on_Seek = fail_while_reading


class ViewIdle(ViewOpen):
    def run_request(self, me: View, src: object, request: Head | Tail | Move | Seek):
        """The first slice at once: a short read ends here."""
        me.start_read(request)
        return None if me.run_slice() else ViewReading

    on_Head = on_Tail = on_Move = on_Seek = run_request

    def on_Cancel(self, me: View, src: object, ev: Cancel):
        log.debug("a Cancel with no read: its Window was posted before the Cancel came")


class ViewReading(ViewOpen):
    """A read in progress."""

    def init(self, me: View):
        return SliceWait

    def exit(self, me: View):
        me.reading.close()

    def on_Cancel(self, me: View, src: object, ev: Cancel):
        me.receiver.post(me.source, Cancelled(), to_obj=me.ninja)
        return ViewIdle


class SliceWait(ViewReading):
    """Between two slices: the thread's other work runs."""

    TIMEOUT = SliceTimer(lambda me: 0.0)

    def on_SliceTimer(self, me: View, src: object, ev: SliceTimer):
        return ViewIdle if me.run_slice() else SliceWait


class JournalSource(ThreadHsmEngine, EventQueueThread):
    """One View per open ScrollNinja."""

    def __init__(self, label: str = "journal-source", index: RamIndex | None = None,
                 channels_db: ChannelsDB | None = None):
        super().__init__(label)
        self.channels_db: ChannelsDB | None = channels_db  # None: a channel is read by its rules alone
        self.index: RamIndex | None = index
        self.views: dict[object, View] = {}

    def handlers(self) -> dict:
        return {
            Open:      self.open_view,
            Head:      self.dispatch_to_view,
            Tail:      self.dispatch_to_view,
            Move:      self.dispatch_to_view,
            Seek:      self.dispatch_to_view,
            Cancel:    self.dispatch_to_view,
            Close:     self.close_view,
            Entry:     self.post_entry,
            Flush:     self.post_flushed,
        }

    def state_generator(self) -> Generator[Any, Any, Any]:
        routes = self.handlers()
        try:
            while True:
                src, event = yield "SERVING"
                if type(event) is PollerShutdown:
                    return
                if type(event) is StateExit:
                    raise event  # a view crashed
                assert type(event) in routes, f"JournalSource: unhandled {event!r} from {src!r}"
                routes[type(event)](src, event)
        finally:
            for view in self.views.values():
                view.__exit__(None, None, None)

    def open_view(self, src: object, event: Open) -> None:
        self.views[src] = View(self, self.thread_state, self, src, event.reply_to).__enter__()

    def dispatch_to_view(self, src: object, event: Head | Tail | Move | Seek | Cancel) -> None:
        self.views[src].dispatch(src, event)

    def close_view(self, src: object, event: Close) -> None:
        self.views.pop(src).__exit__(None, None, None)

    def post_entry(self, src: object, event: Entry) -> None:
        reader = journal.Reader(MERGE_FLAGS)
        try:
            fields = read_entry_fields(reader, event.cursor)
            catalog = read_entry_catalog(reader) if fields else ""
        finally:
            reader.close()
        event.receiver.post(self, Entry(event.cursor, fields=fields, catalog=catalog), to_obj=src)

    def post_flushed(self, src: object, event: Flush) -> None:
        event.reply_to.post(self, Flushed())
