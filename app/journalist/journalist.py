# SPDX-License-Identifier: AGPL-3.0-only
"""journalist.py — Journalist: dropdowns over a ScrollNinja of the local journal.

| node                                         | what                                           |
|----------------------------------------------|------------------------------------------------|
| <Journalist view= live= host=>               | the Query as a query string; 1 while lines may |
|                                              | still arrive; this machine's name              |
|   machines=                                  | how many the journal holds lines of: past one, |
|                                              | each line shows its host=                      |
|   entry= go_back=                            | entry= one up: view= is a new history entry,   |
|                                              | else the shown one rewritten; go_back= one up: |
|                                              | the page goes one entry back, if it made one   |
|   search_mode= search_mode_title=            | RAM or scan (ram_index.describe_search_mode)               |
| <backdrop>                                   | while a dropdown or <notes> is open            |
| <notes>                                      | a channel's, from a dashboard or F2 F3; the    |
|                                              | owner approves there (channel_notes.py)        |
| <context_menu name=> <menu_action name=      | a square's [...]: channel_menu, archive_menu,  |
|   title= glyph=>                             | built_in_menu; a <pick> comes from the square  |
| <Journalist dashboard=>                      | log: the lines; channels: the TreeGrid instead;|
|                                              | squares: the <squares>                         |
| <errors>                                     | why a channel's form was refused               |
| <bar> <dropdown name= title= short= summary= | channel, prio, time                            |
|   progress= kind= accel= tip= open=>         | (kind=range), source, excluded, fields, boot,  |
|                                              | help; dashboard (kind=cycle): F1, a click goes |
|                                              | to the next of DASHBOARDS, nothing opens.      |
|                                              | Off the log only it, settings, workflow, help  |
|                                              | and md are in the bar                          |
| <bar> <toggle name="find" title= tip= on=>   | opens / closes the search bar                  |
| <bar> <chips name="mode"> <chip tip=>        | only filtered (N)                              |
| <bar> <export name="md" href= tip=>          | view.md with the view's query string           |
| <bar> <export name="workflow" href= tip=>    | AgentWorkflow.md, on the dashboards            |
| <bar> <position before= total= progress=>    | ≈line before+1 of total; the census pass       |
| <searchbar> <search text= regex= error=      | the message search; <regex> [.*], <close> [x]  |
|   draft=> <regex> <close>                    |                                                |
| <searchbar> <toggle name="ram" title= tip=   | RAM search on / off (RamIndex.switch), its     |
|   progress= on=>                             | size; the index building fills it              |
| <histogram step=> <tape>                     | error, warning, rest per run of step seconds   |
| <TreeGrid name="channels">                   | channel_grid.py                                |
| <squares>                                    | channel_squares.py                             |
| <ScrollNinja name="lines"> <row> <detail>    | the clicked line: <catalog>, <field name=      |
|                                              | pick=> (1: its name adds a pick), <close>      |

| open     | content                                       | a click on it              |
|----------|-----------------------------------------------|----------------------------|
| settings | F9, on the dashboards alone: <action name=>   | opens the prompt's form;   |
|          | edit_prompt F1, open_archived F2              | the Archive group          |
| prompt   | in settings' window: <panel class="Form">,    | save_template,             |
|          | workflow_form.py                              | reset_template; a <toggle> |
|          |                                               | marks the active prefix    |
| channel  | <options name="CHANNEL"> <opt status=>        | opens it, its own view;    |
|          |                                               | closes                     |
|          | <action name=>: edit (F2 again); restore, on  | done to the open channel;  |
|          | an archived one; notes F3, class waiting: one | notes: their window opens  |
|          | there waits for the owner                     |                            |
| edit     | in channel's window: <panel class="Form">,    | save, create, archive,     |
|          | channel_form.py                               | delete                     |
| prio     | <options name="PRIORITY"> <opt>               | toggle_priority            |
| boot     | <options name="BOOT">                         | the choice; closes         |
| time     | <rangepicker>: Gannet's RangePicker           | sets the range; closes     |
| source   | <tabs> F1.., <tab name="clear"> F4;           | a tab; a value's pick      |
|          | <options name=<field>> a RowWindow            |                            |
| excluded | <options name="EXCLUDED"> <opt field=>        | removes that exclusion     |
| fields   | <options name="FIELDS"> <opt field=>: picks   | removes that pick          |
|          | on fields the source dropdown does not list   |                            |
| help     | <help> <section> <point>, href= a link after  | none                       |
|          | its text; <about> <line>                      |                            |

FILTER <filter> in an open source, excluded or fields dropdown; its text comes here too (VALUE): the
       source list is windowed, the server filters it.
FOLD   unit and identifier values of one shape (star_variable_parts), FOLD_MIN_MEMBERS or more,
       are one row, kind="group", its count their sum; a click on it picks nothing. A folded
       value picked or excluded is listed on its own.
WINDOW the source list holds nodes for twice the rows that fit; <visible> reports them.
OPT    count= the open channel's lines under the boot and priority choice, none on a field the census does not
       tally; on= 1 picked, x excluded, 0 neither.
CLICK  <dropdown> opens or closes, <backdrop> closes, <row> opens its detail; with a
       detail open, a click outside closes it first.
SEARCH Search(text), Search(text, literal) from a selection; a regex that does not compile
       is refused on the field. A key typed on the lines opens the bar with it as the draft.
FOCUS  the ScrollNinja's; keys it does not bind come back (ninja_key). Escape closes the
       detail and the dropdown, with neither open the search, then the log: one entry back. accel=F1..F10 on the buttons,
       F5 the page's (journal.html claims it); the arrows are the browser's (KeyNav).
HISTORY another channel's lines or another dashboard is a new history entry; a filter, a search
       and the scroll rewrite the shown one. Back and Forward: PageAddress.
KEYS   Space and Enter click the focused bar node, Enter on an <opt> closes too. PageUp
       PageDown Home End move the lines; the time picker keeps PageUp/PageDown, takes
       Enter (apply) and Escape (clear).
"""

from __future__ import annotations

import logging
import math
import re
import socket
import time
from collections import Counter
from collections.abc import Set
from dataclasses import dataclass, replace
from itertools import chain
from typing import Any, Callable, Generator

from gannet.eqtp import EventQueueThread
from gannet.hsm import INITIAL_STATE, Engine, Machine, State
from gannet.io_types import StateExit
from gannet.vdom.component import Component
from gannet.vdom.editor import Patchable
from gannet.vdom.keyboard import Keyboard
from gannet.vdom.plane import VISIBLE
from gannet.vdom.row_window import RowWindow
from gannet.vdom.screen import Screen, find_by_path, path_of
from gannet.vdom.server.tree_grid import TreeGrid, TreeRow
from gannet.vdom.server.range_picker import RangePicker
from gannet.vdom.server.scroll_ninja import Jump as NinjaJump
from gannet.vdom.server.scroll_ninja import Line, Requery, ScrollNinja
from gannet.vdom.vdom import CLICK, DROP, KEY, PICK, SETATT, VALUE, VDOM, VTEXT
from gannet.vdom.vtail import VTAPE
from journalist.app_version import compose_version_line
from journalist.census import Buckets, Counts, Histogram, Position, Subscribe, Unsubscribe, Where, list_counted_values, read_boot_id
from journalist.channel_form import ChannelForm
from journalist.channel_grid import ChannelRows, MoveChannel, OpenChannel, OpenNotes, RestoreChannel, compose_channel_title
from journalist.channel_notes import NotesWindow
from journalist.channel_squares import ChannelSquare, ChannelSquares, LevelSection
from journalist.channels import ChannelNote, ChannelSettings, Level, WorkflowPrefixes, WorkflowTemplate
from journalist.ram_index import IndexState, describe_search_mode, compose_switch_label
from journalist.source import (
    ALL_PRIORITIES, BUILT_IN_CHANNELS, BUILT_IN_NAMES, DEFAULT_CHANNEL, DEFAULT_LINES, FACILITY_NAMES, NOISE_LEVEL, PRIORITY_NAMES, SOURCE_FIELDS, Channel, Entry, EntryField, JournalSource, Marker,
    Priorities, Query, Rule, compile_grep_pattern, compose_built_in_channel, compose_channel_name,
    read_channel_id,
)
from journalist.view_md import read_page_address
from journalist.view_url import JOURNAL_FIELD_NAME, to_query_string
from journalist.workflow_form import WorkflowForm
from journalist.workflow_md import WORKFLOW_TEMPLATE

log = logging.getLogger(__name__)

START = Query(
    priorities=ALL_PRIORITIES,
    this_boot=False,
    picks=frozenset(),
    excludes=frozenset(),
    filtered=False,
    since_us=0,
    until_us=0,
    greps=(),
    grep_regex=False,
    channel=DEFAULT_CHANNEL,
)
DASHBOARDS = ("log", "channels", "squares")  # in F1's order; all but the log are open= in the URL
UNCOUNTED = Counts(tally={}, values=list_counted_values({}), boot="", progress=0.0, oldest_us=0, fields={})

_SOURCE_TITLES = {
    "_SYSTEMD_UNIT": "unit",
    "SYSLOG_IDENTIFIER": "identifier",
    "SYSLOG_FACILITY": "facility",
}
_OPT = b'<opt value="" title="" count="" on="0">'


def star_variable_parts(value: str) -> str:
    """A template's instance, digit runs and 8+ hex runs made `*`: session-2.scope is session-*.scope."""
    return re.sub(r"[0-9a-f]{8,}|\d+", "*", re.sub(r"(?<=@).+(?=\.[a-z]+$)", "*", value))


@dataclass(frozen=True)
class Aggregate:
    """Census counts in a scope: one per census publish and scope."""
    counts: Counts
    scope: tuple[int, bool, Priorities]  # the channel, this_boot, priorities
    by_priority: Counter
    by_value: Counter
    values: dict[str, frozenset[str]]  # list_counted_values of the channel's lines
    is_counted: bool  # False: the census has not read the channel's lines yet


def aggregate_counts(counts: Counts, query: Query) -> Aggregate:
    """The open channel's lines: per priority under the boot choice; per (field, value) under boot
    and priority."""
    by_priority, by_value = Counter(), Counter()
    channel_id = query.channel.id
    shares = counts.scopes.get(channel_id, ())
    for priority, tally in shares:
        for (boot, _, field, value), n in tally.items():
            if query.this_boot and boot != counts.boot:
                continue
            if field == "":
                by_priority[str(priority)] += n
            elif priority in query.priorities:
                by_value[(field, value)] += n
    return Aggregate(
        counts,
        (channel_id, query.this_boot, query.priorities),
        by_priority,
        by_value,
        list_counted_values(chain.from_iterable(tally for _, tally in shares)),
        channel_id in counts.scopes
    )


@dataclass(frozen=True)
class Pick:
    """A row menu's choice, from the browser."""
    mode: str  # "filter" | "exclude"
    field: str
    value: str


@dataclass(frozen=True)
class Search:
    """The search field's text; "" clears it. literal: a selection's text, searched as is."""
    text: str
    literal: bool = False


@dataclass(frozen=True)
class PageAddress:
    """Back, Forward: the browser's query string now."""
    query: str


@dataclass(frozen=True)
class RamTick:
    """RAM index progress, redrawn each second."""


@dataclass(frozen=True)
class Jump:
    """A histogram click: its run's start."""
    at_us: int


def compose_channel_query(channel: Channel) -> Query:
    """The channel by its own settings, as channel= alone in a URL."""
    return replace(START, this_boot=channel.this_boot, since_us=channel.since_us, channel=channel)


def refresh_channel_rules(channel: Channel, channels: tuple[Channel, ...], archived: tuple[Channel, ...]) -> Channel:
    """The open channel as the channels have it now, but for its boot and since: the view's own by
    then. One added since the census read them stays as it is."""
    if channel.id in BUILT_IN_NAMES:
        return replace(channel, exclude_rules=compose_built_in_channel(channel.id, channels).exclude_rules)
    every_channel = (*channels, *archived)
    now = {each.id: each for each in every_channel}.get(channel.id, channel)
    return replace(
        channel,
        title=now.title,
        level=now.level,
        mark_sorted=now.mark_sorted,
        rules=now.rules,
        markers=now.markers,
        archived_us=now.archived_us
    )


def with_picks(query: Query, picks: frozenset) -> Query:
    """A new pick turns filtered mode on, the last one leaving turns it off."""
    filtered = True if picks - query.picks else query.filtered and bool(picks)
    return replace(query, picks=picks, filtered=filtered)


def apply_search(greps: tuple[str, ...], regex: bool, query: Query, field: VDOM) -> Query:
    """A regex that does not compile is the user's typo, shown on the field."""
    try:
        for grep in greps:
            compile_grep_pattern(grep, regex)
    except re.error as exc:
        field.tag.write_attr("error", str(exc))
        return query
    field.tag.write_attr("error", "")
    return replace(query, greps=greps, grep_regex=regex, match_all=query.match_all and len(greps) > 1)


def apply_pick(pick: Pick, query: Query) -> Query:
    pair = {(pick.field, pick.value)}
    assert JOURNAL_FIELD_NAME.fullmatch(pick.field), f"pick on a field not named as the journal's {pick.field!r}"
    match pick.mode:
        case "filter":
            return replace(with_picks(query, query.picks | pair), excludes=query.excludes - pair)
        case "exclude":
            return replace(with_picks(query, query.picks - pair), excludes=query.excludes | pair)
    raise AssertionError(f"pick mode {pick.mode!r}")


def toggle_priority(priorities: Priorities, priority: int) -> Priorities:
    """It and above; the same one again: it alone. From there each click adds or takes out a level,
    and the last one's gives back it and above."""
    and_above, alone = range(priority + 1), frozenset({priority})
    match priorities:
        case range():
            return alone if priorities == and_above else and_above
        case frozenset():
            return and_above if priorities == alone else priorities ^ alone


def apply_click(target: VDOM, query: Query) -> Query:
    """A click on an <opt> or <chip>: the Query it makes."""
    group = target.parent_vdom
    name, value = group.tag.attr("name"), target.tag.attr("value")
    if name == "BOOT":
        return replace(query, this_boot=value == "this")
    if name == "mode":
        return replace(query, filtered=not query.filtered)
    if name == "EXCLUDED":
        return replace(query, excludes=query.excludes - {(target.tag.attr("field"), value)})
    if name == "FIELDS":
        return with_picks(query, query.picks - {(target.tag.attr("field"), value)})
    if name == "PRIORITY":
        return replace(query, priorities=toggle_priority(query.priorities, int(value)))
    assert name in SOURCE_FIELDS, f"click on an unknown group {name!r}"
    return with_picks(query, query.picks ^ {(name, value)})


def _add_node(src: bytes, parent: VDOM, **attrs: str) -> VDOM:
    node = VDOM(src, parent=parent)
    for key, value in attrs.items():
        node.tag.write_attr(key, value)
    return node


def _update_attr(node: VDOM, key: str, value: str) -> None:
    if node.tag.attr(key) != value:
        node.tag.write_attr(key, value)


def _value_title(field: str, value: str) -> str:
    return f"{FACILITY_NAMES.get(value, value)} ({value})" if field == "SYSLOG_FACILITY" else value


def list_field_picks(query: Query) -> set[tuple[str, str]]:
    """The picks on fields the source dropdown does not list."""
    return {
        (field, value)
        for field, value in query.picks
        if field not in SOURCE_FIELDS
    }


def compose_value_list(pairs: Set[tuple[str, str]]) -> str:
    """"identifier: sshd, sudo; unit: cron.service"; "" for none."""
    values: dict[str, list[str]] = {}
    for field, value in sorted(pairs):
        values.setdefault(_SOURCE_TITLES.get(field, field), []).append(_value_title(field, value))
    return "; ".join(f"{title}: {', '.join(listed)}" for title, listed in sorted(values.items()))


def _opt_state(group: str, opt: VDOM, query: Query) -> str:
    value = opt.tag.attr("value")
    match group:
        case "CHANNEL":
            return "1" if value == compose_channel_name(query.channel.id) else "0"
        case "PRIORITY":
            return "1" if int(value) in query.priorities else "0"
        case "BOOT":
            return "1" if (value == "this") == query.this_boot else "0"
        case "EXCLUDED":
            return "x"
        case "FIELDS":
            return "1"
    pair = (group, value)
    return "1" if pair in query.picks else "x" if pair in query.excludes else "0"


class NoSourceList:
    """No source tab open."""

    def __init__(self):
        self.rows: VDOM = VDOM(b'<options>')  # never attached: no <visible> names it

    def take(self, fit: int, top: int) -> None:
        raise AssertionError(f"a view report of a source list not open: fit={fit} top={top}")


class SourceList:
    """The source dropdown's rows: every unit, identifier and facility value, folded by shape."""

    FOLD_MIN_MEMBERS = 5  # a shape with this many values is one row
    FOLDING_FIELDS = ("_SYSTEMD_UNIT", "SYSLOG_IDENTIFIER")  # facility codes never fold

    def __init__(self):
        self.values: dict[str, list[tuple[str, str]]] = {field: [] for field in SOURCE_FIELDS}
        self.shape_groups: dict[str, dict[str, frozenset[str]]] = {field: {} for field in SOURCE_FIELDS}
        self.group_members: dict[str, frozenset[str]] = {field: frozenset() for field in SOURCE_FIELDS}
        self.filter_text: str = ""  # the <filter>'s text, lowercased
        self.window: RowWindow | NoSourceList = NoSourceList()
        self.fit: int = 1  # the rows that fit, as the view last said

    def store_values(self, field: str, values: frozenset[str]) -> None:
        """(title, value) pairs, sorted by title, case-insensitively; the values of a
        shape with FOLD_MIN_MEMBERS or more kept apart, for one row."""
        shapes: dict[str, set[str]] = {}
        for value in values if field in self.FOLDING_FIELDS else ():
            shapes.setdefault(star_variable_parts(value), set()).add(value)
        self.shape_groups[field] = {
            shape: frozenset(members)
            for shape, members in shapes.items()
            if len(members) >= self.FOLD_MIN_MEMBERS
        }
        self.group_members[field] = frozenset().union(*self.shape_groups[field].values())
        self.values[field] = sorted(
            (
                (_value_title(field, v), v)
                for v in values
                if v not in self.group_members[field]
            ),
            key=lambda tv: tv[0].casefold()
        )

    def scroll_source_list(self, fit: int, top: int) -> None:
        """The view's report: rows that fit, the first one shown."""
        self.fit = fit
        self.window.take(fit, top)

    def filter_rows(self, text: str) -> None:
        self.filter_text = text.lower()

    def own_rows_of(self, field: str, query: Query) -> list[str]:
        """Folded values picked or excluded: listed on their own."""
        return sorted(
            v for f, v in query.picks | query.excludes
            if f == field and v in self.group_members[field]
        )

    def close_window(self) -> None:
        self.window = NoSourceList()

    def fill_window(self, options: VDOM, field: str, own_rows: list[str]) -> None:
        self.window = RowWindow(options, _draw_source_row)
        self.window.take(self.fit, 0)
        for title, value, kind in self._list_rows(field, own_rows):
            self.window.put((title.casefold(), value, kind), (title, value, kind))

    def _list_rows(self, field: str, own_rows: list[str]) -> Generator[tuple[str, str, str], None, None]:
        """(title, value, kind) under the filter: every value, the folded ones as one row
        and those picked or excluded on their own."""
        for title, value in self.values[field]:
            if self.filter_text in title.lower():
                yield title, value, ""
        for shape, members in self.shape_groups[field].items():
            title = f"{shape} ({len(members):,})"
            if self.filter_text in title.lower():
                yield title, shape, "group"
        for value in own_rows:
            if self.filter_text in value.lower():
                yield _value_title(field, value), value, ""


def _draw_source_row(row: tuple[str, str, str]) -> VDOM:
    title, value, kind = row
    node = VDOM(b'<opt value="" title="" count="" on="0" kind="group">' if kind else _OPT)
    node.tag.set_attrs(value=value, title=title)
    return node


def _build_help_window() -> VDOM:
    """The help dropdown's content: what the screen does not show."""
    node = VDOM(b'<help name="help">')
    node.add_fragment('''
        <section name="llm" icon="✦" title="LLM-first text interface">
            <point href="view.md" text="The same journal as plain text, made for AI agents and scripts:"/>
            <point text="Give an agent that address: each answer says how to ask the next question. It reads lines, statistics and channels, makes channels and keeps notes on them."/>
            <point href="view.md?open=manual" text="Every parameter, with examples:"/>
            <point text="The md button opens the view you are looking at as text."/>
        </section>
        <section name="running" icon="⏻" title="Runs only while you use it">
            <point text="Opening the page starts it; it stops 10 minutes after the last page closes."/>
            <point text="Nothing runs in the background, so there is nothing to shut down."/>
            <point text="How: systemd socket activation. systemd holds the port (journalist.socket) and starts the service on the first connection; the service exits after 10 minutes with no page connected."/>
        </section>
        <section name="reading" icon="⚙" title="It reads the journal through libsystemd">
            <point text="The C library journalctl itself uses (sd-journal): no journalctl process, no text output to parse and break when its format changes."/>
        </section>
        <section name="channels" icon="▤" title="Channels: saved views">
            <point text="F2 picks one. All is every line, Default hides the lines of noise channels, Unsorted is what no sorting channel matches."/>
            <point text="An archived channel costs nothing: no line is matched against it until you restore it, then it is counted on from where it was left. Archive and delete are in its edit window (F2 F2) and in a square's […]. F9 F2 over the channels opens the archive; F2 F2 on an archived channel restores it."/>
            <point text="F1 goes on to the next view: the log, the grid of channels, their squares; a click on a row or a square opens its lines. The other keys are the log's."/>
            <point text="To be rid of a noisy program: exclude it from a line's menu, press F2 twice, Hide them from Default."/>
            <point text="F2 F3 opens the notes of the open channel. F2 F2 edits it; over All, Default or Unsorted it makes a new one of the filter you have. A program makes one with a POST: view.md?open=manual says how."/>
        </section>
        <section name="keyboard" icon="⌨" title="Everything works from the keyboard">
            <point text="Arrow keys move between all buttons and choices. Space or Enter presses."/>
            <point text="The small key next to a control is its shortcut: F1–F10, and F1 F2 F3 on the source tabs, Enter and Esc in the calendar, ? for this help."/>
            <point text="In a short list, type the first letters to jump to a choice."/>
        </section>
        <section name="address" icon="🔗" title="The address bar keeps your view">
            <point text="Filters, search, time range and where you scrolled to are in the URL. Bookmark it or share it."/>
            <point text="Back and Forward go between the channels and dashboards you opened. Esc in the log, with nothing left open, goes back too."/>
        </section>
        <section name="lines" icon="☰" title="Filter from a line">
            <point text="Click a line for what journalctl -x shows about it; its raw fields are folded below."/>
            <point text="Click a program name to add it to the filter or exclude it."/>
            <point text="Click an underlined field name to add that field to the filter; F9 lists those fields, a click there removes one."/>
        </section>
        <section name="search" icon="⌕" title="Search: RAM or scan">
            <point text="The switch at the right end of the search bar (F3) says which, and how much RAM it holds; hover it for more, click it for the other."/>
            <point text="RAM: the journal's text is kept in memory, compressed, so a search jumps straight to the lines that match."/>
            <point text="Scan: every line is read, as journalctl --grep does — the journal indexes fields, not text — so it is slow across old boots."/>
            <point text="Esc or F3 stops a search. Case is ignored; .* for a regular expression."/>
        </section>
        <section name="counts" icon="∑" title="What the numbers count">
            <point text="Counts in the lists and the histogram are of the open channel, under the boot and priority choice; not of the search or the source picks."/>
        </section>
        <section name="security" icon="⚠" title="SECURITY: Anyone who can reach it can read the journal">
            <point text="There is no login. Whoever reaches this address and port sees everything below."/>
            <point text="It shows what your user can read. In the systemd-journal, wheel or adm group that is the log of every service, including any secret a program wrote there."/>
            <point text="The connection is plain HTTP, not encrypted."/>
            <point text="It never changes the journal and runs no commands. Whoever reaches it can also make channels and write or delete notes."/>
            <point text="To keep it on this machine, choose 127.0.0.1 in make install. On any other address, firewall the port."/>
            <point text="Recommended way to run it for other machines: behind an edge HTTP reverse proxy (Caddy, nginx) that adds HTTPS and a login, with Journalist itself on 127.0.0.1."/>
        </section>
        <about name="about">
            <line text="Journalist — systemd journal viewer in the browser: search, filter and follow journalctl logs"/>
            <line name="version" text=""/>
            <line text="© 2025–2026 Oleg Deomidoff &lt;oleg.deomi@gmail.com&gt;"/>
            <line text="Free software under the GNU AGPL v3 (AGPL-3.0-only), with no warranty"/>
        </about>
        '''.encode())
    node.xpath('about/line[@name="version"]').tag.set_attrs(text=compose_version_line())

    if WORKFLOW_TEMPLATE.is_file():
        node.xpath('section[@name="llm"]').add_fragment('''
            <point href="AgentWorkflow.md" text="An agent's work order: how to go from a log line to a fix, and the channels not fixed yet:"/>
            <point text="Its text is yours to change: F9 F1 over the channels. Whoever reaches this page can change it too."/>
            '''.encode())
    return node


class Bar:
    """Buttons and summaries always; the open dropdown's content while open."""

    def __init__(self, parent: VDOM, zone: Callable[[], str], levels: tuple[Level, ...], dashboard: str,
                 count_notes: Callable[[int], int], read_template: Callable[[], WorkflowTemplate],
                 read_prefixes: Callable[[], WorkflowPrefixes]):
        self.parent: VDOM = parent
        self.zone: Callable[[], str] = zone  # the browser's IANA zone: the picker's days are its days
        self.picker: RangePicker = RangePicker(lambda: int(time.time() * 1_000_000))
        self.oldest_us: int = 0  # the journal's first line, the picker's oldest day
        self.bar: VDOM = VDOM(b'<bar name="bar">', parent=parent)
        # short: the title when the bar runs out of room; F5 is the page's
        self.bar.add_fragment(b'''
            <dropdown name="dashboard" title="view" short="view" summary="" progress="" kind="cycle" accel="F1" tip="What is under the bar: the log, the grid of channels, their squares. A click goes to the next." open="0"/>
            <dropdown name="channel" title="channel" short="ch" summary="" progress="" kind="channel" accel="F2" open="0" status=""/>
            <toggle name="find" title="Search" tip="" on="0" accel="F3"/>
            <dropdown name="prio" title="priority" short="prio" summary="" progress="" kind="list" accel="F4" tip="Only the lines of this priority or a more severe one. A click on the chosen one again: it alone, and the next clicks add others." open="0"/>
            <dropdown name="time" title="time" short="" summary="" progress="" kind="range" accel="F5" tip="Only the lines of this time range." open="0"/>
            <dropdown name="source" title="source" short="src" summary="" progress="" kind="" accel="F6" open="0"/>
            <chips name="mode" title="">
                <chip title="" on="0" accel="F7"/>
            </chips>
            <dropdown name="excluded" title="excluded" short="exld" summary="" progress="" kind="" accel="F8" open="0"/>
            <dropdown name="fields" title="fields" short="flds" summary="" progress="" kind="" accel="F9" open="0"/>
            <dropdown name="boot" title="" short="" summary="" progress="" kind="list" accel="F10" open="0"/>
            <dropdown name="help" title="?" short="" summary="" progress="" kind="help" accel="?" tip="Help: channels, keys, search, security, and the text interface for AI agents." open="0"/>
            <export name="md" title="md" href="view.md" tip="This view as plain text, for scripts and AI agents."/>
            <position name="position" before="" total="" progress="0"/>
            ''')
        self.find: VDOM = self.bar.xpath('toggle[@name="find"]')
        self.dropdowns: dict[str, VDOM] = {
            name: self.bar.xpath(f'dropdown[@name="{name}"]')
            for name in ("channel", "prio", "time", "boot", "source", "excluded", "fields", "help")
        }
        self.dropdowns["edit"] = self.dropdowns["channel"]  # the form is in the channel's window
        self.filtered: VDOM = self.bar.xpath('chips[@name="mode"]/chip')
        self.dashboard_button: VDOM = self.bar.xpath('dropdown[@name="dashboard"]')
        self.dashboard: str = dashboard  # one of DASHBOARDS: what is under the bar
        self.log_items: tuple[VDOM, ...] = tuple(self.bar.nested)
        self.dropdowns["settings"] = VDOM(
            b'<dropdown name="settings" title="settings" short="set" summary="" progress="" kind="settings" accel="F9" '
            b'tip="The text of AgentWorkflow.md, the instructions agents get; the archived channels." open="0">'
        )
        self.dropdowns["prompt"] = self.dropdowns["settings"]
        workflow = VDOM(
            b'<export name="workflow" title="AgentWorkflow" href="AgentWorkflow.md" '
            b'tip="The instructions for AI agents, with the channels not fixed yet. Give an agent this link.">'
        )
        self.dashboard_items: tuple[VDOM, ...] = (
            self.dashboard_button,
            self.dropdowns["settings"],
            *((workflow,) if WORKFLOW_TEMPLATE.is_file() else ()),
            self.dropdowns["help"],
            self.bar.xpath('export[@name="md"]'),
        )
        self.levels: dict[str, Level] = {level.id: level for level in levels}
        self.count_notes: Callable[[int], int] = count_notes
        self.form: ChannelForm = ChannelForm(START, levels, count_notes)  # the last one opened
        self.read_template: Callable[[], WorkflowTemplate] = read_template
        self.read_prefixes: Callable[[], WorkflowPrefixes] = read_prefixes
        self.workflow_form: WorkflowForm = WorkflowForm(WorkflowPrefixes("", "", "proactive"), WorkflowTemplate("", ""))  # the last one opened
        self.counts: Counts = UNCOUNTED
        self.markdown: VDOM = self.bar.xpath('export[@name="md"]')
        self.position: VDOM = self.bar.xpath('position')
        self.searchbar: VDOM = VDOM(b'<searchbar name="searchbar">')
        self.searchbar.add_fragment(b'''
            <search name="search" text="" regex="0" error="" draft="">
                <regex name="regex"/>
                <close name="close"/>
            </search>
            <toggle name="ram" title="" tip="" progress="1" on="0"/>
            ''')
        self.search: VDOM = self.searchbar.xpath('search')
        self.regex: VDOM = self.search.xpath('regex')
        self.search_close: VDOM = self.search.xpath('close')
        self.ram: VDOM = self.searchbar.xpath('toggle')  # last, at the right
        self.search_open: bool = False
        self.draft_count: int = 0
        self.draft_text: str = ""  # every key typed on the lines since the bar opened
        self.help: VDOM = _build_help_window()
        self.source_list: SourceList = SourceList()
        self._aggregate: Aggregate = aggregate_counts(UNCOUNTED, START)
        self.open: str = ""  # the open dropdown's name, the page's own word for it; "edit": the channel's, its form; "prompt": the settings', theirs
        self.delete_confirms: set[int] = set()  # the square whose delete waits for its second press
        self.filter: VDOM = VDOM(b'<filter name="filter" autofocus="1">')  # first focused, drawn under the tabs
        self.source_mode: int = 0
        self._content_key: tuple = ()  # what the open dropdown's content was built from

    def apply_bar_click(self, target: VDOM, query: Query) -> Query:
        """A click on bar furniture changes what is open; on an <opt> or <chip>, the Query."""
        match target.vdom_name:
            case b"dropdown":
                is_open = bool(self.open) and self.dropdowns[self.open] is target
                self.open = "" if is_open else target.tag.attr("name")
                if self.open == "source":
                    self.open_tab_with_picks(query)
            case b"tab" if target.tag.attr("name") == "clear":
                query = with_picks(query, frozenset())
            case b"tab":
                self.source_mode = target.parent_vdom.nested.index(target)
            case b"opt" if target.tag.attr("kind") == "group":
                pass  # the folded values: one is picked from a line's menu
            case _:
                query = apply_click(target, query)
                if target.parent_vdom.tag.attr("name") == "BOOT":
                    self.open = ""
        return query

    def open_tab_with_picks(self, query: Query) -> None:
        """The source dropdown opens on a tab with picks: the shown one when it has some,
        else the first that does; none picked, the last one shown."""
        tabs_with_picks = [i for i, f in enumerate(SOURCE_FIELDS) if any(field == f for field, _ in query.picks)]
        if tabs_with_picks and self.source_mode not in tabs_with_picks:
            self.source_mode = tabs_with_picks[0]

    def show_next_dashboard(self) -> None:
        self.dashboard = DASHBOARDS[(DASHBOARDS.index(self.dashboard) + 1) % len(DASHBOARDS)]
        self.open = ""

    def close_dropdown(self) -> None:
        self.open = ""

    def type_search_key(self, char: str) -> None:
        """A key typed on the lines: the search bar opens with it in the field. The draft
        carries all of them: keys typed before the field exists would overwrite each other.
        An open dropdown closes: one floating thing at a time."""
        self.search_open = True
        self.open = ""
        self.draft_count += 1
        self.draft_text += char
        self.search.tag.write_attr("draft", f"{self.draft_count}:{self.draft_text}")

    def toggle_search(self, query: Query) -> Query:
        """Closing the bar clears the search, as a browser's find bar does; opening it closes
        an open dropdown."""
        if self.search_open or query.greps:
            self.search_open = False
            return replace(query, greps=(), match_all=False)
        self.search_open = True
        self.open = ""
        return query

    def show_query(self, query: Query, counts: Counts) -> None:
        """Summaries always; content rebuilt when what it shows changed, then marked."""
        self.counts = counts
        # once per census publish, and only for the lists that show it: the tally holds a key per value per level
        lists_counts = self.open in ("prio", "source", "excluded", "fields")
        if lists_counts and (self._aggregate.counts is not counts or self._aggregate.scope != (query.channel.id, query.this_boot, query.priorities)):
            before, self._aggregate = self._aggregate, aggregate_counts(counts, query)
            for field, values in self._aggregate.values.items():
                if values != before.values[field]:
                    self.source_list.store_values(field, values)
        on_screen = self._aggregate.is_counted and bool(counts.tally)
        picks_per_field = Counter(field for field, _ in query.picks)
        progress = "" if counts.progress >= 1.0 else f"{int(counts.progress * 100)}%"
        match query.priorities:
            case range():
                prio_summary = "all" if query.priorities == ALL_PRIORITIES else f"{PRIORITY_NAMES[query.priorities[-1]]} and above"
            case frozenset():
                prio_summary = ", ".join(PRIORITY_NAMES[level] for level in sorted(query.priorities)) + " only"
        source_summary = ", ".join(
            f"{_SOURCE_TITLES[f]} {picks_per_field[f]}"
            for f in SOURCE_FIELDS
            if picks_per_field[f]
        )

        d = self.dropdowns
        _update_attr(d["channel"], "summary", compose_channel_title(query.channel))
        _update_attr(self.dashboard_button, "summary", self.dashboard)
        _update_attr(d["prio"], "summary", prio_summary)
        _update_attr(d["boot"], "summary", "this boot" if query.this_boot else "all boots")
        _update_attr(d["source"], "summary", source_summary or "all")
        _update_attr(d["excluded"], "summary", str(len(query.excludes)))
        _update_attr(d["fields"], "summary", str(len(list_field_picks(query))))
        d["time"].tag.set_attrs(since=str(query.since_us), until=str(query.until_us))
        self.oldest_us = counts.oldest_us
        _update_attr(d["prio"], "progress", progress)
        _update_attr(d["source"], "progress", progress)
        _update_attr(self.position, "progress", str(int(counts.progress * 100)))

        _update_attr(self.search, "text", (" & " if query.match_all else " | ").join(query.greps))  # one term the field's own; a URL's several shown
        searching = self.search_open or bool(query.greps)
        _update_attr(self.find, "on", "1" if searching else "0")
        bar_shows = searching and self.dashboard == "log"
        if bar_shows and self.searchbar.parent_vdom is None:
            self.parent.append_child(self.searchbar, index=self.parent.nested.index(self.bar) + 1)
        elif not bar_shows and self.searchbar.parent_vdom is not None:
            self.parent.remove_child(self.searchbar)
            _update_attr(self.search, "draft", "")  # a reopened bar starts from an empty field
            self.draft_text = ""
        _update_attr(self.search, "regex", "1" if query.grep_regex else "0")
        _update_attr(self.filtered, "title", f"only filtered ({len(query.picks)})")
        _update_attr(self.filtered, "short", f"filt ({len(query.picks)})")
        _update_attr(self.filtered, "on", "1" if query.filtered else "0")
        view = self.compose_view(query)
        if self.dashboard == "squares":
            view = "open=channels"  # one page there for both dashboards
        href = f"view.md?{view}" if view else "view.md"
        _update_attr(self.markdown, "href", href)
        _update_attr(d["channel"], "status", self.read_channel_status(compose_channel_name(query.channel.id)))
        self.show_button_tips(query)
        self.place_bar_items()

        for dropdown in d.values():
            _update_attr(dropdown, "open", "1" if self.open and dropdown is d[self.open] else "0")
        self.build_dropdown(query)
        for options in (d[self.open].nested if self.open else ()):
            if options.vdom_name == b"tabs":
                *field_tabs, clear = options.nested
                for i, tab in enumerate(field_tabs):
                    _update_attr(tab, "on", "1" if i == self.source_mode else "0")
                _update_attr(clear, "title", f"Clear {len(query.picks)}")
                continue
            if options.vdom_name == b"action" and options.tag.attr("name") == "notes":
                _update_attr(options, "class", "act waiting" if query.channel.id in self.counts.waiting_counts else "act")
                continue
            group = options.tag.attr("name")
            for opt in options.nested if options.vdom_name == b"options" else ():
                _update_attr(opt, "on", _opt_state(group, opt, query))
                if group != "BOOT" and opt.tag.attr("count") is not None:  # the boot choice has no count
                    self._count_opt(group, opt, on_screen)

    def place_bar_items(self) -> None:
        """The log's buttons filter its lines: over a dashboard they are out of the bar, their keys with them."""
        items = self.log_items if self.dashboard == "log" else self.dashboard_items
        for item in [item for item in self.bar.nested if item not in items]:
            self.bar.remove_child(item)
        for index, item in enumerate(items):
            if item.parent_vdom is None:
                self.bar.append_child(item, index=index)

    def show_button_tips(self, query: Query) -> None:
        """Each button's hover text, whole: in a narrow bar only its key is on screen."""
        status = self.dropdowns["channel"].tag.attr("status")
        terms = ", ".join(f"“{term}”" for term in query.greps)
        picks = compose_value_list(query.picks)
        excludes = compose_value_list(query.excludes)
        field_picks = compose_value_list(list_field_picks(query))
        source_picks = compose_value_list(query.picks - list_field_picks(query))
        unapplied = "" if query.filtered else " Not applied now: F7 is off."

        tips = {
            self.dropdowns["channel"]: f"The open channel{f', its status now: {status}' if status else ''}. A click lists them all; F2 again edits it, F3 opens its notes.",
            self.find: f"Searching the messages for {terms}. A click ends it." if terms else "Search the text of the messages.",
            self.dropdowns["boot"]: "Only the lines since the last boot." if query.this_boot else "The lines of every boot of every machine in the journal.",
            self.dropdowns["source"]: f"{source_picks}.{unapplied}" if source_picks else "Every unit, identifier and facility. A click picks some.",
            self.filtered: (
                "Nothing is picked: every line shows." if not picks
                else f"On, only these lines show: {picks}." if query.filtered
                else f"Off, every line shows. On, only: {picks}."
            ),
            self.dropdowns["excluded"]: f"Hidden: {excludes}." if excludes else "Nothing is hidden. Exclude a program from its menu on a line.",
            self.dropdowns["fields"]: f"{field_picks}.{unapplied}" if field_picks else "No journal field is picked. Pick one from an opened line.",
        }
        for button, tip in tips.items():
            _update_attr(button, "tip", tip)

    def compose_view(self, query: Query) -> str:
        """The page's query string: the lines', or the dashboard's."""
        return to_query_string(query) if self.dashboard == "log" else f"open={self.dashboard}"

    def read_channel_status(self, name: str) -> str:
        """"" while it is not counted."""
        count = self.counts.channels.get(read_channel_id(name))
        return count.status if count is not None else ""

    def _count_opt(self, group: str, opt: VDOM, on_screen: bool) -> None:
        """An <opt>'s count= of the open channel's lines under the boot and priority choice; a channel's, all it has."""
        if group == "CHANNEL":
            channel_count = self.counts.channels.get(read_channel_id(opt.tag.attr("value")))
            _update_attr(
                opt,
                "count",
                ""
                if channel_count is None
                else str(channel_count.total)
            )
            _update_attr(opt, "status", self.read_channel_status(opt.tag.attr("value")))
            return
        if group == "PRIORITY":
            lines = self._aggregate.by_priority[opt.tag.attr("value")]
        elif opt.tag.attr("kind") == "group":
            members = self.source_list.shape_groups[group][opt.tag.attr("value")]
            lines = sum(self._aggregate.by_value[(group, v)] for v in members)
        else:
            field = opt.tag.attr("field") or group
            lines = self._aggregate.by_value[(field, opt.tag.attr("value"))]
        count = str(lines) if on_screen else ""
        _update_attr(opt, "count", count)

    def build_dropdown(self, query: Query) -> None:
        """The open dropdown's content, built anew when what it shows changed."""
        field = SOURCE_FIELDS[self.source_mode]
        home = self.dropdowns[self.open] if self.open in ("channel", "source", "excluded", "fields") else None  # those hold a <filter>
        if self.filter.parent_vdom is not home:
            self.source_list.filter_rows("")  # a filter (re)placed: its field starts empty in the browser
        own_rows = self.source_list.own_rows_of(field, query)
        content_key = (
            self.open,
            field,
            self.source_list.values[field],
            self.source_list.shape_groups[field],
            self.source_list.filter_text,
            own_rows,
            (self.counts.channel_list, query.channel) if self.open == "channel" else (),
            query.excludes if self.open == "excluded" else (),
            query.picks if self.open == "fields" else (),
            len(self.counts.archived) if self.open == "settings" else 0,
        ) if self.open != "edit" else ("edit", query.channel.id)  # what is typed stays while the counts come
        if content_key == self._content_key:
            return  # what it shows is the same: nothing rebuilt
        self._content_key = content_key

        self.source_list.close_window()
        for dropdown in self.dropdowns.values():
            dropdown.remove_child(*[
                n for n in dropdown.nested
                if n is not self.filter
            ])
        if self.filter.parent_vdom is not None and self.filter.parent_vdom is not home:
            self.filter.parent_vdom.remove_child(self.filter)
        if home is not None and self.filter.parent_vdom is None:
            home.append_child(self.filter)

        match self.open:
            case "edit":
                self.form = ChannelForm(query, tuple(self.levels.values()), self.count_notes)
                self.dropdowns["edit"].append_child(self.form.panel)
            case "settings":
                if WORKFLOW_TEMPLATE.is_file():
                    self.dropdowns["settings"].add_fragment(b'<action name="edit_prompt" class="act" title="edit prompt" accel="F1"/>')
                archived = _add_node(b'<action name="open_archived" class="act" title="" accel="F2">', self.dropdowns["settings"])
                archived.tag.set_attrs(title=f"open archived ({len(self.counts.archived)})")
            case "prompt":
                self.workflow_form = WorkflowForm(self.read_prefixes(), self.read_template())
                self.dropdowns["prompt"].append_child(self.workflow_form.panel)
            case "channel":
                if query.channel.archived_us:
                    self.dropdowns["channel"].add_fragment(b'<action name="restore" class="act" title="restore" accel="F2"/>')
                else:
                    edit = _add_node(b'<action name="edit" class="act" title="" accel="F2">', self.dropdowns["channel"])
                    edit.tag.set_attrs(title="new channel" if query.channel.id in BUILT_IN_NAMES else "edit channel")
                notes = _add_node(b'<action name="notes" class="act" title="" accel="F3">', self.dropdowns["channel"])
                notes.tag.set_attrs(title=f"notes: {self.count_notes(query.channel.id)}")
                options = _add_node(b'<options name="CHANNEL" title="channel">', self.dropdowns["channel"])
                for channel in (*BUILT_IN_CHANNELS.values(), *self.counts.channel_list):
                    _add_node(
                        b'<opt value="" title="" count="" on="0" status="">',
                        options,
                        value=compose_channel_name(channel.id),
                        title=compose_channel_title(channel)
                    )
            case "prio":
                options = _add_node(b'<options name="PRIORITY" title="priority">', self.dropdowns["prio"])
                for i, name in enumerate(PRIORITY_NAMES):
                    _add_node(_OPT, options, value=str(i), title=name)
            case "boot":
                self.dropdowns["boot"].add_fragment(b'''
                    <options name="BOOT" title="boot">
                        <opt value="this" title="this boot" count="" on="0"/>
                        <opt value="all" title="all boots" count="" on="0"/>
                    </options>
                    ''')
            case "time":
                self.picker.open(self.dropdowns["time"], query.since_us, query.until_us, self.oldest_us, self.zone())
            case "source":
                tabs = _add_node(b'<tabs name="tabs">', self.dropdowns["source"])
                for i, f in enumerate(SOURCE_FIELDS):
                    _add_node(b'<tab name="" title="" on="0" accel="">', tabs, name=f, title=_SOURCE_TITLES[f], accel=f"F{i + 1}")
                # F4: F5 is this dropdown's own key, which closes it
                _add_node(b'<tab name="clear" title="" on="0" accel="F4">', tabs)
                options = _add_node(
                    b'<options name="" title="">',
                    self.dropdowns["source"],
                    name=field,
                    title=_SOURCE_TITLES[field]
                )
                self.source_list.fill_window(options, field, own_rows)
            case "excluded":
                options = _add_node(b'<options name="EXCLUDED" title="excluded">', self.dropdowns["excluded"])
                self.list_field_values(options, query.excludes)
            case "fields":
                options = _add_node(b'<options name="FIELDS" title="fields">', self.dropdowns["fields"])
                self.list_field_values(options, list_field_picks(query))
            case "help":
                self.dropdowns["help"].append_child(self.help)

    def list_field_values(self, options: VDOM, pairs: Set[tuple[str, str]]) -> None:
        """An <opt> per (field, value), named by both, in the names' order; count= only on
        the fields the census tallies."""
        labels = sorted(
            (
                (f"{_SOURCE_TITLES.get(f, f)}: {_value_title(f, v)}", f, v)
                for f, v in pairs
            ),
            key=lambda lfv: lfv[0].casefold()
        )
        for label, f, v in labels:
            opt = _add_node(b'<opt field="" value="" title="" on="">', options, field=f, value=v, title=label)
            if f in SOURCE_FIELDS:
                opt.tag.set_attrs(count="")


@dataclass(frozen=True)
class NewTop:
    """The top line's new time."""
    us: int


@dataclass(frozen=True)
class NewScope:
    """The Query, changed."""
    query: Query


@dataclass(frozen=True)
class NewCounts:
    """The census counted more."""


class PositionRequests(Machine):
    """Census Where requests for the top line: one in flight, the newest top next."""

    CHART = lambda: {  # noqa: E731
        INITIAL_STATE: PositionIdle,
        PositionIdle: {
            NewTop: (None, PositionRequesting),
            NewScope: (None, PositionRequesting),
            NewCounts: (None, PositionRequesting),
        },
        PositionRequesting: {
            NewTop: (None, PositionStale),
            NewScope: (None, PositionStale),
            NewCounts: (None, PositionStale),
            Position: PositionIdle,
        },
        PositionStale: {
            NewTop: None,
            NewScope: None,
            NewCounts: None,
            Position: (PositionIdle, PositionRequesting),
        },
    }

    def __init__(self, engine: Engine, owner: Component, census: EventQueueThread, query: Query):
        """engine: the page's thread, which gets the Positions."""
        super().__init__(engine, owner)
        self.census: EventQueueThread = census
        self.query: Query = query
        self.boot: str = read_boot_id()
        self.top_us: int = 0
        self.last_request: tuple[int, Query] = (0, query)  # what the request in flight, or the last one, was for

    def is_request_due(self) -> bool:
        return bool(self.top_us) and self.last_request != (self.top_us, self.query)


class PositionTop(State, machine=PositionRequests):
    def init(self, me: PositionRequests):
        return PositionIdle


class PositionIdle(PositionTop):
    def on_NewTop(self, me: PositionRequests, src: object, ev: NewTop):
        me.top_us = ev.us
        return PositionRequesting if me.is_request_due() else None

    def on_NewScope(self, me: PositionRequests, src: object, ev: NewScope):
        me.query = ev.query
        return PositionRequesting if me.is_request_due() else None

    def on_NewCounts(self, me: PositionRequests, src: object, ev: NewCounts):
        """The same top time has a new count of lines before it."""
        me.last_request = (0, me.query)
        return PositionRequesting if me.is_request_due() else None

    def on_Position(self, me: PositionRequests, src: object, ev: Position):
        assert False, f"a Position with no Where in flight: {ev!r}"


class PositionRequesting(PositionTop):
    def entry(self, me: PositionRequests):
        me.last_request = (me.top_us, me.query)
        boot = me.boot if me.query.this_boot else ""
        me.census.post(me.parent, Where(boot, me.query.priorities, me.top_us, me.engine, me.query.channel.id))

    def on_NewTop(self, me: PositionRequests, src: object, ev: NewTop):
        me.top_us = ev.us
        return PositionStale if me.is_request_due() else None

    def on_NewScope(self, me: PositionRequests, src: object, ev: NewScope):
        me.query = ev.query
        return PositionStale if me.is_request_due() else None

    def on_NewCounts(self, me: PositionRequests, src: object, ev: NewCounts):
        me.last_request = (0, me.query)
        return PositionStale if me.is_request_due() else None

    def on_Position(self, me: PositionRequests, src: object, ev: Position):
        return PositionIdle


class PositionStale(PositionTop):
    """A Where in flight, outdated."""

    def on_NewTop(self, me: PositionRequests, src: object, ev: NewTop):
        me.top_us = ev.us

    def on_NewScope(self, me: PositionRequests, src: object, ev: NewScope):
        me.query = ev.query

    def on_NewCounts(self, me: PositionRequests, src: object, ev: NewCounts):
        me.last_request = (0, me.query)

    def on_Position(self, me: PositionRequests, src: object, ev: Position):
        """Idle when the top line came back to the one the request was for."""
        return PositionRequesting if me.is_request_due() else PositionIdle


class HistogramRequests(Machine):
    """Census Buckets into a VTAPE: one request in flight, the newest scope next."""

    CHART = lambda: {  # noqa: E731
        INITIAL_STATE: HistogramIdle,
        HistogramIdle: {
            NewScope: HistogramRequesting,
            NewCounts: HistogramRequesting,
        },
        HistogramRequesting: {
            NewScope: HistogramStale,
            NewCounts: HistogramStale,
            Buckets: HistogramIdle,
        },
        HistogramStale: {
            NewScope: None,
            NewCounts: None,
            Buckets: HistogramRequesting,
        },
    }

    def __init__(self, engine: Engine, owner: Component, census: EventQueueThread, query: Query):
        """engine: the page's thread, which gets the Buckets."""
        super().__init__(engine, owner)
        self.census: EventQueueThread = census
        self.node: VDOM = _add_node(b'<histogram name="histogram" step="60">', owner)
        channels = b'<channel name="error" unit="lines"/><channel name="warning" unit="lines"/><channel name="rest" unit="lines"/>'
        self.tape: VTAPE = VTAPE(b'<tape stream="histogram">', self.node, channels=channels)
        self.boot: str = read_boot_id()
        self.query: Query = query
        self.on_tape: Buckets = Buckets(0, 60, ())

    def draw_buckets(self, buckets: Buckets) -> None:
        """Only the runs that changed are written: a tape row resends once rewritten."""
        old, start, step = self.on_tape, buckets.start_s, buckets.step_s
        if (old.start_s, old.step_s) != (start, step):
            self.tape.drop(-math.inf, math.inf)
            rows = range(len(buckets.counts))
        else:
            self.tape.drop(start + len(buckets.counts) * step, math.inf)
            rows = [i for i, c in enumerate(buckets.counts) if i >= len(old.counts) or old.counts[i] != c]
        columns = {
            name: [buckets.counts[i][s] for i in rows]
            for s, name in enumerate(("error", "warning", "rest"))
        }
        times = [float(start + i * step) for i in rows]
        self.tape.write({"_time": times} | columns)
        _update_attr(self.node, "step", str(step))
        self.on_tape = buckets


class HistogramTop(State, machine=HistogramRequests):
    def init(self, me: HistogramRequests):
        return HistogramIdle


class HistogramIdle(HistogramTop):
    def on_NewScope(self, me: HistogramRequests, src: object, ev: NewScope):
        me.query = ev.query
        return HistogramRequesting

    def on_NewCounts(self, me: HistogramRequests, src: object, ev: NewCounts):
        return HistogramRequesting

    def on_Buckets(self, me: HistogramRequests, src: object, ev: Buckets):
        assert False, f"Buckets with no Histogram in flight: {ev!r}"


class HistogramRequesting(HistogramTop):
    def entry(self, me: HistogramRequests):
        q = me.query
        boot = me.boot if q.this_boot else ""
        me.census.post(me.parent, Histogram(boot, q.priorities, q.since_us, q.until_us, me.engine, q.channel.id))

    def on_NewScope(self, me: HistogramRequests, src: object, ev: NewScope):
        me.query = ev.query
        return HistogramStale

    def on_NewCounts(self, me: HistogramRequests, src: object, ev: NewCounts):
        return HistogramStale

    def on_Buckets(self, me: HistogramRequests, src: object, ev: Buckets):
        me.draw_buckets(ev)
        return HistogramIdle


class HistogramStale(HistogramTop):
    """A request in flight, outdated."""

    def on_NewScope(self, me: HistogramRequests, src: object, ev: NewScope):
        me.query = ev.query

    def on_NewCounts(self, me: HistogramRequests, src: object, ev: NewCounts):
        pass  # noisy: one a census publish

    def on_Buckets(self, me: HistogramRequests, src: object, ev: Buckets):
        me.draw_buckets(ev)
        return HistogramRequesting


@dataclass(frozen=True)
class OpenEntry:
    """A click on a line: its fields wanted under its row."""
    row: VDOM
    cursor: str


@dataclass(frozen=True)
class CloseEntry:
    """The detail closes."""


class Detail(Machine):
    """The clicked line's fields, under its <row>."""

    CHART = lambda: {  # noqa: E731
        INITIAL_STATE: NoDetail,
        NoDetail: {
            OpenEntry: DetailLoading,
            CloseEntry: None,
            Entry: None,
        },
        DetailLoading: {
            OpenEntry: DetailLoading,
            CloseEntry: NoDetail,
            Entry: (None, DetailOnScreen),
        },
        DetailOnScreen: {
            OpenEntry: DetailLoading,
            CloseEntry: NoDetail,
            Entry: None,
        },
    }

    def __init__(self, engine: Engine, owner: Component, source: JournalSource):
        """engine: the page's thread, which gets the Entries."""
        super().__init__(engine, owner)
        self.source: JournalSource = source
        self.node: VDOM = VDOM(b'<detail name="detail">')
        self.opening: OpenEntry = OpenEntry(VDOM(b'<row name="">'), "")  # the last line opened


class DetailTop(State, machine=Detail):
    def init(self, me: Detail):
        return NoDetail


class NoDetail(DetailTop):
    def on_OpenEntry(self, me: Detail, src: object, ev: OpenEntry):
        me.opening = ev
        return DetailLoading

    def on_CloseEntry(self, me: Detail, src: object, ev: CloseEntry):
        pass  # noisy: every click and Escape closes

    def on_Entry(self, me: Detail, src: object, ev: Entry):
        log.debug(f"the Entry of {ev.cursor} after its detail closed")


class DetailLoading(DetailTop):
    def entry(self, me: Detail):
        me.source.post(me.parent, Entry(me.opening.cursor, me.engine))

    def on_OpenEntry(self, me: Detail, src: object, ev: OpenEntry):
        me.opening = ev
        return DetailLoading

    def on_CloseEntry(self, me: Detail, src: object, ev: CloseEntry):
        return NoDetail

    def on_Entry(self, me: Detail, src: object, ev: Entry):
        if ev.cursor == me.opening.cursor and me.opening.row.parent_vdom is not None:
            if ev.catalog:
                _add_node(b'<catalog>', me.node).append_child(VTEXT(ev.catalog))
            for field in ev.fields or (EntryField("gone", "the line was rotated out of the journal", False),):
                node = _add_node(b'<field name="" pick="">', me.node, name=field.name, pick="1" if field.pickable else "0")
                node.append_child(VTEXT(field.text))
            VDOM(b'<close name="close">', parent=me.node)
            me.opening.row.append_child(me.node)
            return DetailOnScreen
        log.debug(f"the Entry of {ev.cursor}: another line opened since, or its row scrolled away")
        return None


class DetailOnScreen(DetailTop):
    def on_OpenEntry(self, me: Detail, src: object, ev: OpenEntry):
        me.opening = ev
        return DetailLoading

    def on_CloseEntry(self, me: Detail, src: object, ev: CloseEntry):
        return NoDetail

    def on_Entry(self, me: Detail, src: object, ev: Entry):
        log.debug(f"the Entry of {ev.cursor}: an earlier line's, or this one's requested twice")

    def exit(self, me: Detail):
        me.node.remove_child(*me.node.nested)
        if me.node.parent_vdom is not None:
            me.node.parent_vdom.remove_child(me.node)


class KeyFocus:
    """Where the keyboard focus goes after an event."""

    def __init__(self, screen: Screen, bar: Bar):
        self.screen: Screen = screen
        self.keyboard: Keyboard = screen.keyboard
        self.bar: Bar = bar

    def read_focus(self) -> tuple[str, str]:
        return self.bar.open, path_of(self.keyboard.focused)

    def settle_focus(self, before: tuple[str, str], fallback: VDOM) -> None:
        """Once everything is drawn. An opened dropdown takes it (KeyNav enters it), a closed one keeps it on its
        button; content rebuilt under it in an open one hands it back to the dropdown
        (KeyNav re-enters: the filter); else a rebuilt node keeps it by path, fallback
        takes what is left. A node moved with it is focused anew: the page knows its path."""
        was_open, path = before
        keyboard, bar = self.keyboard, self.bar
        attached = _is_attached(keyboard.focused, self.screen)
        if bar.open and bar.open != was_open:
            keyboard.focus(bar.dropdowns[bar.open])
        elif was_open and bar.open != was_open and bar.dropdowns[was_open] in keyboard.focus_path:
            keyboard.focus(bar.dropdowns[was_open])
        elif not attached and bar.open and bar.dropdowns[bar.open] in keyboard.focus_path:
            keyboard.focus(bar.dropdowns[bar.open])
        elif not attached:
            component_id, _, rest = path[1:].partition("/")
            component = next(n for n in keyboard.focus_path if isinstance(n, Component) and n.local_id == component_id)
            keyboard.focus(find_by_path(component, rest) or fallback)
        elif path_of(keyboard.focused) != keyboard.node.tag.attr("focus"):
            keyboard.focus(keyboard.focused)


def _browser_zone(screen: Screen) -> str:
    assert screen.zone, "a time range opened before the browser's <hello tz=>"
    return screen.zone


def _is_attached(node: VDOM, screen: Screen) -> bool:
    while node.parent_vdom is not None:
        node = node.parent_vdom
    return node is screen.vdom


def _live_flag(query: Query) -> str:
    """Re-read on every event, a census publish among them: a bound ahead passes."""
    return "0" if query.until_us and query.until_us < time.time() * 1_000_000 else "1"


class QuerySteering:
    """One page's Query and what steers it: each page event's handler, the bar, the detail,
    the census requests and the focus."""

    def __init__(self, owner: Journalist, screen: Screen, source: JournalSource, census: EventQueueThread,
                 thread: EventQueueThread, ninja: ScrollNinja, bar: Bar, positions: PositionRequests,
                 histogram: HistogramRequests, detail: Detail, query: Query, grid: TreeGrid, rows: ChannelRows,
                 squares: ChannelSquares, read_channel: Callable[[int], Channel], mark_visit: Callable[[int], None],
                 add_channel: Callable[[ChannelSettings, tuple[Rule, ...], tuple[Marker, ...]], int],
                 change_channel: Callable[[int, ChannelSettings, tuple[Rule, ...], tuple[Marker, ...]], None],
                 move_channel: Callable[[int, str], None], archive_channel: Callable[[int], None],
                 restore_channel: Callable[[int], None], delete_channel: Callable[[int], None], read_notes: Callable[[int], list[ChannelNote]],
                 store_choice: Callable[[int, int, int, int, str], None], send_back: Callable[[int, int, int, str], None],
                 save_workflow: Callable[[WorkflowPrefixes, WorkflowTemplate], None], reset_template: Callable[[], None]):
        """read_channel, mark_visit, add_channel, change_channel, move_channel, archive_channel, restore_channel, delete_channel, read_notes, store_choice, send_back, save_workflow, reset_template:
        channels.db3's, the page's server's."""
        self.save_workflow: Callable[[WorkflowPrefixes, WorkflowTemplate], None] = save_workflow
        self.reset_template: Callable[[], None] = reset_template
        self.read_notes: Callable[[int], list[ChannelNote]] = read_notes
        self.store_choice: Callable[[int, int, int, int, str], None] = store_choice  # channel, note, when it was read as written, position, comment
        self.send_back: Callable[[int, int, int, str], None] = send_back  # as store_choice, no position
        self.move_channel: Callable[[int, str], None] = move_channel
        self.archive_channel: Callable[[int], None] = archive_channel
        self.restore_channel: Callable[[int], None] = restore_channel
        self.delete_channel: Callable[[int], None] = delete_channel
        self.add_channel: Callable[[ChannelSettings, tuple[Rule, ...], tuple[Marker, ...]], int] = add_channel
        self.change_channel: Callable[[int, ChannelSettings, tuple[Rule, ...], tuple[Marker, ...]], None] = change_channel
        self.grid: TreeGrid = grid
        self.rows: ChannelRows = rows
        self.squares: ChannelSquares = squares
        self.read_channel: Callable[[int], Channel] = read_channel
        self.mark_visit: Callable[[int], None] = mark_visit
        self.owner: Journalist = owner
        self.screen: Screen = screen
        self.source: JournalSource = source
        self.census: EventQueueThread = census
        self.thread: EventQueueThread = thread
        self.ninja: ScrollNinja = ninja
        self.bar: Bar = bar
        self.positions: PositionRequests = positions
        self.histogram: HistogramRequests = histogram
        self.query: Query = query
        self.counts: Counts = UNCOUNTED
        self.detail: Detail = detail
        self.backdrop: VDOM = VDOM(b'<backdrop name="backdrop">')
        self.notes: NotesWindow = NotesWindow(DEFAULT_LINES, "", [])  # the last one opened; on the page while open
        self.key_focus: KeyFocus = KeyFocus(screen, bar)
        self.ram_tick_pending: bool = False
        self.start: str = ""  # the ScrollNinja position of a PageAddress, spent by show_after_event
        self.entry_place: tuple[str, int] = self.read_place()  # what the browser's history entry shows
        self.entry_count: int = 0
        self.go_back_count: int = 0

    def read_place(self) -> tuple[str, int]:
        """What makes a history entry: the dashboard, or the log of one channel."""
        dashboard = self.bar.dashboard
        return dashboard, self.query.channel.id if dashboard == "log" else 0

    def handlers(self) -> dict:
        return {
            Counts:   self.update_counts,
            Buckets:  self.histogram.dispatch,
            Jump:     self.jump_lines,
            OpenChannel: self.open_row_channel,
            MoveChannel: self.move_row_channel,
            OpenNotes: self.open_row_notes,
            PageAddress: self.show_page_address,
            RestoreChannel: self.restore_row_channel,
            Position: self.show_position,
            Entry:    self.detail.dispatch,
            CLICK:    self.apply_page_click,
            DROP:     self.apply_square_drop,
            KEY:      self.apply_key_press,
            PICK:     self.apply_menu_pick,
            Pick:     self.apply_line_pick,
            RamTick: self.disarm_ram_tick,
            Search:   self.apply_search_text,
            SETATT:   self.write_form_value,
            VALUE:    self.apply_field_value,
            VISIBLE:  self.scroll_visible_rows,
        }

    def update_counts(self, src: object, ev: Counts) -> None:
        self.counts = ev
        channel = refresh_channel_rules(self.query.channel, ev.channel_list, ev.archived)
        self.query = replace(self.query, channel=channel)
        self.positions.dispatch(self.owner, NewCounts())
        self.histogram.dispatch(self.owner, NewCounts())

    def open_row_channel(self, src: object, ev: OpenChannel) -> None:
        self.query = self.open_channel(ev.channel_id)

    def show_page_address(self, src: object, ev: PageAddress) -> None:
        """A dashboard keeps the open channel, its row the focused one. Refused (the channel deleted since):
        the view stays, the reason at the view button."""
        self.owner.clear_errors("page_address")
        try:
            query, start, dashboard = read_page_address(ev.query, self.read_channel)
        except ValueError as exc:
            self.owner.show_error("page_address", str(exc), cls="page_address", rel='dropdown[name="dashboard"]')
            return

        bar = self.bar
        self.detail.dispatch(self.owner, CloseEntry())
        if self.is_notes_open():
            self.owner.remove_child(self.notes)
        bar.open, bar.search_open, bar.dashboard = "", False, dashboard
        bar.delete_confirms.clear()

        if dashboard == "log":
            if query == self.query:  # show_after_event reads a changed one alone
                self.thread.asap(self.owner, Requery(query), self.ninja)
            self.mark_open_channel()
            self.query, self.start = query, start
            self.mark_open_channel()
        self.entry_place = self.read_place()

    def move_row_channel(self, src: object, ev: MoveChannel) -> None:
        """The grid shows it by the census's next counts, as every channel's change."""
        self.move_channel(ev.channel_id, ev.level_id)

    def open_row_notes(self, src: object, ev: OpenNotes) -> None:
        self.open_notes(ev.channel_id)

    def restore_row_channel(self, src: object, ev: RestoreChannel) -> None:
        self.restore_channel(ev.channel_id)

    def apply_menu_pick(self, src: object, ev: PICK) -> None:
        """A square's menu: the dashboards show it by the next counts."""
        self.bar.delete_confirms.clear()
        match ev:
            case PICK(target=[VDOM(parent_vdom=ChannelSquare(channel_id=channel_id)), *_], choice=[choice, *_]):
                self.act_on_channel(choice.tag.attr("name"), channel_id)
            case _:
                raise AssertionError(f"picked: {ev!r}")

    def act_on_channel(self, action: str, channel_id: int) -> None:
        match action:
            case "notes":
                self.open_notes(channel_id)
            case "archive":
                if channel_id == self.query.channel.id:
                    self.leave_open_channel()
                self.archive_channel(channel_id)
            case "restore":
                self.restore_channel(channel_id)
            case "delete":
                self.bar.delete_confirms.add(channel_id)
            case "delete_now":
                if channel_id == self.query.channel.id:
                    self.leave_open_channel()
                self.delete_channel(channel_id)
            case _:
                raise AssertionError(f"no channel action {action!r}")

    def leave_open_channel(self) -> None:
        """To Default, the dashboard as it is."""
        self.mark_open_channel()
        self.query = replace(self.query, channel=self.read_channel(DEFAULT_LINES))

    def open_notes(self, channel_id: int) -> None:
        """Read now, at the press."""
        if self.is_notes_open():  # a second press, sent before the backdrop came
            self.owner.remove_child(self.notes)
        title = compose_channel_title(self.read_channel(channel_id))
        self.notes = NotesWindow(channel_id, title, self.read_notes(channel_id))
        self.owner.append_child(self.notes)

    def save_owner_decision(self, action: str) -> None:
        """Refused, the window stays, the reason at the buttons."""
        window, note = self.notes, self.notes.waiting[0]
        read_us = max(note.time_us, note.state_us)
        self.owner.clear_errors("approval")
        try:
            if action == "send_back":
                self.send_back(window.channel_id, note.id, read_us, window.comment)
            else:
                self.store_choice(window.channel_id, note.id, read_us, int(action), window.comment)
        except ValueError as exc:
            self.owner.show_error("approval", str(exc), cls="approval", rel='action[name="send_back"]')
            return
        self.owner.remove_child(window)

    def is_notes_open(self) -> bool:
        return self.notes.parent_vdom is not None

    def apply_square_drop(self, src: object, ev: DROP) -> None:
        """The squares show it as the grid does: by the next counts."""
        match ev:
            case DROP(target=[ChannelSquare(parent_vdom=level), *_], onto=[LevelSection() as onto, *_]) if level is onto:
                pass  # put back where it was
            case DROP(target=[ChannelSquare(channel_id=channel_id), *_], onto=[LevelSection(level_id=level_id), *_]):
                self.move_channel(channel_id, level_id)
            case _:
                raise AssertionError(f"dropped: {ev!r}")

    def open_channel(self, channel_id: int) -> Query:
        """The channel's own view, in the log. Read anew: its -24h counts from now."""
        channel = self.read_channel(channel_id)
        self.bar.open, self.bar.search_open, self.bar.dashboard = "", False, "log"
        if channel_id != self.query.channel.id:
            self.mark_open_channel()
            self.query = replace(self.query, channel=channel)
            self.mark_open_channel()
        return compose_channel_query(channel)

    def write_form_value(self, src: object, ev: SETATT) -> None:
        self.owner.patch(ev.node.tag.attr("id"), ev.attrs, "page")

    def save_channel_form(self, button: str) -> Query:
        """The channel then shown by its own view, in the log.
        A new noise one: Default, its lines gone.
        Refused, the window stays, the reason at the button."""
        form = self.bar.form
        self.owner.clear_errors("channel_form")
        try:
            settings, rules, markers = form.read_settings(), form.read_rules(), form.read_markers()
            if button == "create":
                added = self.add_channel(settings, rules, markers)
                return self.open_channel(DEFAULT_LINES if settings.level == NOISE_LEVEL else added)
            self.change_channel(form.channel_id, settings, rules, markers)
        except ValueError as exc:
            self.owner.show_error("channel_form", str(exc), cls="channel_form", rel='option_button, control[name="create"]')
            return self.query
        return self.open_channel(form.channel_id)

    def save_workflow_form(self) -> None:
        """Refused, the window stays, the reason at the button."""
        values = self.bar.workflow_form.values
        self.owner.clear_errors("workflow_form")
        try:
            self.save_workflow(self.bar.workflow_form.read_prefixes(), WorkflowTemplate(values["workflow_title"], values["workflow_text"]))
        except ValueError as exc:
            self.owner.show_error("workflow_form", str(exc), cls="workflow_form", rel='control[name="save_template"]')
            return
        self.bar.close_dropdown()

    def mark_open_channel(self) -> None:
        """The owner has it open, or just had; a built-in one keeps no visit."""
        if self.query.channel.id not in BUILT_IN_NAMES:
            self.mark_visit(self.query.channel.id)

    def jump_lines(self, src: object, ev: Jump) -> None:
        self.ninja.safe_send(self.owner, NinjaJump(f"p:{ev.at_us}"))

    def show_position(self, src: object, ev: Position) -> None:
        self.bar.position.tag.set_attrs(before=str(ev.before), total=str(ev.total))
        self.positions.dispatch(src, ev)

    def apply_page_click(self, src: object, ev: CLICK) -> None:
        closes_detail = ev.node.parent_vdom in (self.ninja, self.detail.node)
        detail_open = self.detail.state is not NoDetail
        self.detail.dispatch(self.owner, CloseEntry())
        if detail_open and closes_detail:
            return  # the click that closes the detail does nothing else
        self.query = self.apply_target_click(ev.node)

    def apply_key_press(self, src: object, key: KEY) -> None:
        bar = self.bar
        match key:
            case KEY(key="Enter" | "Escape", mods="") if bar.open == "time":
                range_choice = bar.picker.key(key.key)
                self.query = replace(self.query, since_us=range_choice.since_us, until_us=range_choice.until_us)
                bar.close_dropdown()
                key.done()
            case KEY(key="Enter" | " ", mods="") if key.focused is not self.ninja:
                self.detail.dispatch(self.owner, CloseEntry())
                self.query = self.apply_target_click(key.focused)
                if key.key == "Enter" and key.focused.vdom_name == b"opt" and key.focused.tag.attr("kind") != "group":
                    bar.open = ""
                key.done()
            case KEY(key=str(char), mods=mods) if bar.dashboard == "log" and bar.open != "edit" and not self.is_notes_open() and len(char) == 1 and not set(mods) & {"c", "a"}:
                bar.type_search_key(char)
                key.done()
            case KEY(key="PageUp" | "PageDown") if bar.open == "time":
                bar.picker.shift(-1 if key.key == "PageUp" else 1)
                key.done()
            case KEY(key="PageUp" | "PageDown" | "Home" | "End", mods="") if key.focused is not self.ninja and bar.dashboard == "log":
                self.thread.asap(self.owner, key, self.ninja)  # the lines' keys wherever the focus is; the ninja owns its done()
            case KEY(key="Escape") if self.is_notes_open():
                self.owner.remove_child(self.notes)
                key.done()
            case KEY(key="Escape"):
                if not bar.open and self.detail.state is NoDetail:
                    self.key_focus.keyboard.focus(self.find_dashboard_focus())
                    if bar.dashboard == "log":
                        if bar.search_open or self.query.greps:  # as F3: closes and clears, a read stops
                            self.query = bar.toggle_search(self.query)
                        else:
                            self.go_back_count += 1
                self.detail.dispatch(self.owner, CloseEntry())
                bar.open = ""
                bar.delete_confirms.clear()
                key.done()
            case _:
                key.done()

    def apply_line_pick(self, src: object, ev: Pick) -> None:
        self.query = apply_pick(ev, self.query)

    def disarm_ram_tick(self, src: object, ev: RamTick) -> None:
        self.ram_tick_pending = False

    def apply_search_text(self, src: object, ev: Search) -> None:
        if ev.text:
            regex = self.query.grep_regex and not ev.literal
            self.query = apply_search((ev.text,), regex, self.query, self.bar.search)
        else:  # the field emptied: the bar closes
            self.bar.search_open = False
            self.query = replace(self.query, greps=(), match_all=False)

    def apply_field_value(self, src: object, ev: VALUE) -> None:
        [target] = ev.target
        if self.bar.picker.holds(target):
            self.bar.picker.value(target, ev.value)
        else:
            assert target is self.bar.filter, f"a VALUE from {target!r}"
            self.bar.source_list.filter_rows(ev.value)

    def scroll_visible_rows(self, src: object, ev: VISIBLE) -> None:
        match ev:
            case VISIBLE(node, top, fit) if node is self.bar.source_list.window.rows:
                self.bar.source_list.scroll_source_list(fit, top)
            case VISIBLE():
                pass  # a list rebuilt since its view measured: the new one reports anew

    def apply_target_click(self, target: VDOM) -> Query:
        """A click on target: the mouse's, or Enter / Space on the focused node. Any but on their form closes the notes."""
        bar, query, index = self.bar, self.query, self.source.index
        match target:
            case VDOM(vdom_name=b"action", parent_vdom=VDOM(parent_vdom=window)) if window is self.notes:
                self.save_owner_decision(target.tag.attr("name"))
                return query
        if self.is_notes_open():
            self.owner.remove_child(self.notes)
        bar.delete_confirms.clear()
        match target:
            case VDOM(vdom_name=b"action", parent_vdom=ChannelSquare(channel_id=channel_id)):
                self.act_on_channel(target.tag.attr("name"), channel_id)
                return self.query
            case VDOM(vdom_name=b"action", parent_vdom=window) if window is bar.dropdowns["channel"]:
                match target.tag.attr("name"):
                    case "edit":
                        bar.open = "edit"
                    case "restore":
                        self.restore_channel(query.channel.id)
                        bar.close_dropdown()
                    case "notes":
                        bar.close_dropdown()
                        self.open_notes(query.channel.id)
                return query
            case VDOM(vdom_name=b"action", parent_vdom=window) if window is bar.dropdowns["settings"]:
                match target.tag.attr("name"):
                    case "edit_prompt":
                        bar.open = "prompt"
                    case "open_archived":
                        bar.close_dropdown()
                        self.key_focus.keyboard.focus(self.open_archive())
                return query
            case self.notes.close:
                return query
            case TreeRow():  # Enter on a grid's row
                return self.open_channel(self.rows.read_row_channel(target))
            case ChannelSquare():
                return self.open_channel(target.channel_id)
            case LevelSection():
                target.toggle_section()
                return query
            case VDOM(vdom_name=b"opt", parent_vdom=options) if options.tag.attr("name") == "CHANNEL":
                return self.open_channel(read_channel_id(target.tag.attr("value")))
            case bar.dashboard_button:
                bar.show_next_dashboard()
                return query
            case VDOM(vdom_name=b"choice", parent_vdom=VDOM(vdom_name=b"option_button")):
                return self.save_channel_form(target.tag.attr("name"))
            case VDOM(vdom_name=b"control"):
                match target.tag.attr("name"):
                    case "create":  # over a built-in channel
                        return self.save_channel_form("create")
                    case "archive" | "delete_now" as action:
                        default = self.open_channel(DEFAULT_LINES)
                        self.act_on_channel(action, bar.form.channel_id)
                        return default
                    case "delete":
                        bar.form.show_delete_confirm()
                        self.key_focus.keyboard.focus(bar.form.panel.xpath('control[@name="keep"]'))
                    case "keep":
                        bar.form.show_channel_actions()
                        self.key_focus.keyboard.focus(bar.form.panel.xpath('control[@name="delete"]'))
                    case "save_template":
                        self.save_workflow_form()
                    case "reset_template":
                        self.reset_template()
                        bar.close_dropdown()
                return query
            case VDOM(vdom_name=b"toggle", parent_vdom=panel) if panel is bar.workflow_form.panel:
                bar.workflow_form.activate_prefix(target.tag.attr("name"))
                return query
            case bar.find | bar.search_close:
                return bar.toggle_search(query)
            case bar.ram if index is not None:
                index.switch(not index.enabled)
                return query
            case bar.regex:
                return apply_search(query.greps, not query.grep_regex, query, bar.search)
            case VDOM(vdom_name=b"backdrop"):
                bar.open = ""
                return query
            case VDOM(parent_vdom=parent) if parent is self.ninja:
                self.detail.dispatch(self.owner, OpenEntry(target, self.ninja.line_of(target).cursor))
                return query
            case VDOM() if bar.picker.holds(target):
                range_choice = bar.picker.click(target)
                if range_choice is None:
                    return query  # a day picked, the range not applied yet
                bar.close_dropdown()
                return replace(query, since_us=range_choice.since_us, until_us=range_choice.until_us)
            case _:
                return bar.apply_bar_click(target, query)

    def show_after_event(self, before: Query, dashboard_before: str, focus_before: tuple[str, str]) -> None:
        """What every event leaves to do: a changed Query read and counted anew, the
        backdrop, the bar, the focus and the page's own attributes."""
        owner, bar = self.owner, self.bar
        if replace(self.query, channel=before.channel) != before:
            bar.dashboard = "log"  # a filter picked is one of the lines
        if self.query != before:
            # next round: a key handed over by ninja_key runs inside the ninja's generator
            self.thread.asap(owner, Requery(self.query), self.ninja)
            self.positions.dispatch(owner, NewScope(self.query))
            self.histogram.dispatch(owner, NewScope(self.query))
        if self.start:  # after the Requery, which goes to the tail
            self.thread.asap(owner, NinjaJump(self.start), self.ninja)
            self.start = ""
        window_open = bar.open or self.is_notes_open()
        if window_open and self.backdrop.parent_vdom is None:
            owner.append_child(self.backdrop, index=0)
        elif not window_open and self.backdrop.parent_vdom is not None:
            owner.remove_child(self.backdrop)
        if bar.open != "edit":
            owner.clear_errors("channel_form")
        if bar.open != "prompt":
            owner.clear_errors("workflow_form")
        if not self.is_notes_open():
            owner.clear_errors("approval")
        bar.show_query(self.query, self.counts)
        match bar.dashboard:
            case "channels":
                self.rows.show_counts(self.grid, self.counts, self.query.channel.id, self.screen.zone or "UTC")
            case "squares":
                self.squares.show_counts(self.counts, self.query.channel.id, bar.delete_confirms)
        self.key_focus.settle_focus(focus_before, self.find_dashboard_focus())
        if bar.dashboard != dashboard_before:
            self.key_focus.keyboard.focus(self.find_dashboard_focus())
        self.show_page_attrs()

    def open_archive(self) -> VDOM:
        """The dashboard's Archive group, opened: where the focus goes in it."""
        match self.bar.dashboard:
            case "channels":
                return self.rows.open_archive(self.grid, self.query.channel.id)
            case "squares":
                return self.squares.open_archive()
            case dashboard:
                raise AssertionError(f"no archive on {dashboard!r}")

    def find_dashboard_focus(self) -> VDOM:
        """What is under the bar: the lines, or the open channel's row or square."""
        match self.bar.dashboard:
            case "log":
                return self.ninja
            case "channels":
                return self.rows.find_channel_row(self.grid, self.query.channel.id)
            case "squares":
                return self.squares.find_focus_square(self.query.channel.id)
            case dashboard:
                raise AssertionError(f"no dashboard {dashboard!r}")

    def show_page_attrs(self) -> None:
        """view=, entry=, go_back=, live=, and the search mode: RAM or scan, for the selection's button; the
        search bar's RAM switch. While the index builds, a tick a second moves its progress."""
        owner, bar, index = self.owner, self.bar, self.source.index
        _update_attr(owner, "dashboard", bar.dashboard)
        place = self.read_place()
        if place != self.entry_place:
            self.entry_place = place
            self.entry_count += 1
            owner.clear_errors("page_address")
        _update_attr(owner, "entry", str(self.entry_count))
        _update_attr(owner, "go_back", str(self.go_back_count))
        _update_attr(owner, "view", bar.compose_view(self.query))
        _update_attr(owner, "live", _live_flag(self.query))
        _update_attr(owner, "machines", str(len(self.counts.machines)))
        zone = self.screen.zone or "UTC"
        label, detail = describe_search_mode(index, zone)
        ram_on = index is not None and index.on
        _update_attr(owner, "search_mode", label)
        _update_attr(owner, "search_mode_title", detail)
        words, tip = compose_switch_label(index, zone)
        ram_attrs = {
            "title": words,
            "tip": tip,
            "progress": f"{index.measure_progress():.3f}" if ram_on else "1",
            "on": "1" if ram_on else "0",
        }
        for key, value in ram_attrs.items():
            _update_attr(bar.ram, key, value)
        # "off" while on: switched on, the census thread not started on it yet
        if ram_on and index.state in (IndexState.BUILDING, IndexState.OFF) and not self.ram_tick_pending:
            self.ram_tick_pending = True
            self.thread.events.set_timeout(1.0, RamTick(), dst=owner)


class Journalist(Component, Patchable):
    """The bar plus the ScrollNinja it steers."""

    keyboard = True  # a focused bar node's keys come here

    def component(
        self, screen: Screen, source: JournalSource, census: EventQueueThread, thread: EventQueueThread,
        query: Query, start: str, dashboard: str, levels: tuple[Level, ...],
        read_channel: Callable[[int], Channel], mark_visit: Callable[[int], None],
        add_channel: Callable[[ChannelSettings, tuple[Rule, ...], tuple[Marker, ...]], int],
        change_channel: Callable[[int, ChannelSettings, tuple[Rule, ...], tuple[Marker, ...]], None],
        move_channel: Callable[[int, str], None],
        archive_channel: Callable[[int], None],
        restore_channel: Callable[[int], None],
        delete_channel: Callable[[int], None],
        count_notes: Callable[[int], int],
        read_notes: Callable[[int], list[ChannelNote]],
        store_choice: Callable[[int, int, int, int, str], None],
        send_back: Callable[[int, int, int, str], None],
        read_template: Callable[[], WorkflowTemplate],
        read_prefixes: Callable[[], WorkflowPrefixes],
        save_workflow: Callable[[WorkflowPrefixes, WorkflowTemplate], None],
        reset_template: Callable[[], None],
    ) -> Generator[Any, Any, Any]:
        """query, start and dashboard come from the page URL; start: a ScrollNinja position."""
        bar = self.bar = Bar(self, lambda: _browser_zone(screen), levels, dashboard, count_notes, read_template, read_prefixes)
        rows = ChannelRows(self, thread, levels)
        squares = ChannelSquares(levels)
        bar.show_query(query, UNCOUNTED)
        _update_attr(self, "host", socket.gethostname())

        with (
            PositionRequests(thread, self, census, query) as self.positions,
            HistogramRequests(thread, self, census, query) as histogram,
            Detail(thread, self, source) as detail,
            ScrollNinja(screen, source, thread, query, self, start, parent_vdom=self) as ninja,
            TreeGrid(
                screen,
                source_root=rows.root,
                hide_root=True,
                columns=ChannelRows.COLUMNS,
                corner="channel",
                actions=rows,
                parent_vdom=self
            ) as grid,
        ):
            histogram.dispatch(self, NewCounts())
            ninja.tag.set_attrs(name="lines", autofocus="1")  # VdomFocusHSM re-entering the Journalist lands here
            grid.tag.set_attrs(name="channels")
            self.append_child(squares)
            self.add_fragment(b'''
                <context_menu name="channel_menu">
                    <menu_action name="notes" title="notes" glyph="glyphs/file-text"/>
                    <menu_action name="archive" title="archive" glyph="Freeline/SVG/32/archive"/>
                    <menu_action name="delete" title="delete" glyph="Freeline/SVG/32/trash"/>
                </context_menu>
                <context_menu name="archive_menu">
                    <menu_action name="notes" title="notes" glyph="glyphs/file-text"/>
                    <menu_action name="restore" title="restore" glyph="glyphs/reply"/>
                    <menu_action name="delete" title="delete" glyph="Freeline/SVG/32/trash"/>
                </context_menu>
                <context_menu name="built_in_menu">
                    <menu_action name="notes" title="notes" glyph="glyphs/file-text"/>
                </context_menu>
                ''')
            self.ninja = ninja
            steering = self.steering = QuerySteering(
                self,
                screen,
                source,
                census,
                thread,
                ninja,
                bar,
                self.positions,
                histogram,
                detail,
                query,
                grid,
                rows,
                squares,
                read_channel,
                mark_visit,
                add_channel,
                change_channel,
                move_channel,
                archive_channel,
                restore_channel,
                delete_channel,
                read_notes,
                store_choice,
                send_back,
                save_workflow,
                reset_template
            )
            steering.mark_open_channel()
            steering.show_page_attrs()
            routes = steering.handlers()
            census.post(self, Subscribe(thread))
            self.screen_commit()
            try:
                while True:
                    src, event = yield "FILTERING"
                    if type(event) is StateExit:
                        raise event  # a machine crashed
                    assert type(event) in routes, f"Journalist: unhandled {event!r} from {src!r}"
                    before, dashboard_before, focus_before = steering.query, bar.dashboard, steering.key_focus.read_focus()
                    routes[type(event)](src, event)
                    steering.show_after_event(before, dashboard_before, focus_before)
                    self.screen_commit()
            finally:
                census.post(self, Unsubscribe())
                steering.mark_open_channel()

    def patch(self, node_id: str, attrs: dict[str, str], author: str) -> None:
        """A field of the channel form, the settings or the notes' approval, committed in the browser."""
        if node_id == "approval_comment":
            self.steering.notes.comment = attrs["value"]
            return
        form = self.bar.workflow_form if node_id in self.bar.workflow_form.values else self.bar.form
        form.write_value(node_id, attrs["value"])

    def ninja_key(self, key: KEY) -> None:
        """ScrollNinja's observer: a key it does not bind, into this generator."""
        self.safe_send(self.ninja, key)

    def ninja_top(self, line: Line) -> None:
        """ScrollNinja's observer: the census is asked where the new top line sits."""
        self.positions.dispatch(self.ninja, NewTop(int(line.attrs["ts"])))

    def on_focus(self) -> VDOM:
        return self.ninja
