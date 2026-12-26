# SPDX-License-Identifier: AGPL-3.0-only
"""Journalist — clicks become Queries, the ScrollNinja is requeried, the bar mirrors Query and
Counts, and a dropdown's content exists only while it is open."""

from __future__ import annotations

import html
import logging
import re
from dataclasses import replace
import time
from xml.etree.ElementTree import fromstring

import pytest

from gannet.hsm.engine import TestEngine
from gannet.vdom.keyboard import Keyboard
from gannet.vdom.screen import Screen, path_of
from gannet.vdom.server.scroll_ninja import Appended, Cancel, Cancelled, Head, Line, Scroll, ScrollNinja, Seek, Tail, Viewport, Window
from gannet.vdom.editor import Patchable
from gannet.vdom.vdom import CLICK, DROP, KEY, PICK, SETATT, VALUE
from journalist.app_version import compose_version_line
from journalist.census import Buckets, Counts, Histogram, Position, Subscribe, Where, list_counted_values
import journalist.ram_index as ram_index
from journalist.ram_index import Budget, RamIndex, IndexState
from gannet.vdom.vdom import VDOM
import journalist.journalist as journalist_module
from journalist.journalist import (START, CloseEntry, Journalist, aggregate_counts, Jump, NewCounts, NewScope, NewTop, OpenEntry, PageAddress, Pick, Search,
                                   Detail, DetailLoading, HistogramRequests, NoDetail, PositionRequests, _build_help_window, star_variable_parts)
from journalist.channel_form import list_form_values
from journalist.channels import ChannelNote, ChannelSettings, Level, NoteChoice, WorkflowPrefixes, WorkflowTemplate
from journalist.source import (ALL_LINES, DEFAULT_CHANNEL, DEFAULT_LINES, PRIORITY_NAMES, Channel, Entry, EntryField, Marker, Query, Rule,
                               compose_built_in_channel)
from journalist.census import ChannelCount, StoreCount
from journalist.view_url import from_query_string, rule_from_query_string


def no_channel(channel_id: int):
    assert channel_id == DEFAULT_LINES, f"channel {channel_id} read"
    return DEFAULT_CHANNEL


LEVELS = (Level("top-priority", "Top priority", "red", 0), Level("noise", "Noise", "", 3))


def no_edit(*args):
    raise AssertionError(f"channels.db3 written: {args}")


CHANNEL_ARGS = ("log", LEVELS, no_channel, lambda channel_id: None, no_edit, no_edit, no_edit, no_edit, no_edit, no_edit, lambda channel_id: 0, lambda channel_id: [],
                no_edit, no_edit, no_edit, no_edit, no_edit, no_edit)


class _Posts:
    """A thread: what is posted to it, and what is asap'd, run by _send after each event."""

    created: list["_Posts"] = []
    index = None  # as a JournalSource with RAM search off

    def __init__(self):
        self.posted = []
        self.pending = []
        _Posts.created.append(self)

    def post(self, src, data, to_obj=None):
        self.posted.append(data)

    def asap(self, src, data, to_obj):
        self.pending.append((src, data, to_obj))


class _PageThread(_Posts, TestEngine):
    """The page's thread: its machines' engine too."""

    def __init__(self):
        TestEngine.__init__(self)
        _Posts.__init__(self)


def _counts(tally: dict, boot: str = "now", progress: float = 1.0, oldest_us: int = 0) -> Counts:
    """A census publish of this tally, its values listed as the census lists them."""
    return Counts(tally, list_counted_values(tally), boot, progress, oldest_us, {}, scopes={DEFAULT_LINES: _scope(tally)})


def _scope(tally: dict) -> tuple:
    """The tally as a channel's lines, each with the priority it was logged with."""
    return tuple(
        (priority, {key: n for key, n in tally.items() if key[1] == priority})
        for priority in range(8)
    )


def _listed(**fields: tuple[str, ...]) -> dict:
    """A line of each value in another boot: listed in the source dropdown, counted under all boots alone."""
    return {("old", 6, field, value): 1 for field, values in fields.items() for value in values}


def _send(dst, src, data):
    """One event, then every round it asap'd, as the thread's loop runs them."""
    dst.safe_send(src, data)
    _rounds()


def _visible(screen, rows, top: int, fit: int):
    """The page's WindowList measure, through the screen's route as the browser sends it."""
    com_id = path_of(rows)[1:].partition("/")[0]
    screen.com_event(com_id, f'<visible row="{top}" rows="{fit}" col="0" cols="1">{rows.vdom_id.decode()}</visible>')
    _rounds()


def _fkey(screen, name: str):
    """An F-key as Gannet's Keyboard dispatches it: an accelerator's click when one is on
    the focus path, else a key to the focused component."""
    screen.keyboard._dispatch(fromstring(f'<key seq="1" v="0" code="{name}" key="{name}" mods=""/>'))
    _rounds()


def _rounds():
    while pending := [p for t in _Posts.created for p in t.pending]:
        for t in _Posts.created:
            t.pending = []
        for src, data, dst in pending:
            dst.safe_send(src, data)


def _open():
    _Posts.created = []
    screen = Screen(b'<screen id="t">')
    source, census, thread = _Posts(), _Posts(), _PageThread()
    Keyboard(screen, thread)
    screen.zone = "UTC"  # as <hello tz=> sets it
    journalist = Journalist(screen, source, census, thread, START, "", *CHANNEL_ARGS, parent_vdom=screen.vdom)
    screen.wired_components[journalist.local_id] = journalist  # as a page's first frame wires it
    return screen, source, census, journalist


def _open_with(index):
    """_open, its source holding a RamIndex."""
    _Posts.created = []
    screen = Screen(b'<screen id="t">')
    source, census, thread = _Posts(), _Posts(), _PageThread()
    source.index = index
    Keyboard(screen, thread)
    screen.zone = "UTC"
    journalist = Journalist(screen, source, census, thread, START, "", *CHANNEL_ARGS, parent_vdom=screen.vdom)
    screen.wired_components[journalist.local_id] = journalist  # as a page's first frame wires it
    return screen, source, census, journalist


def _content(dropdown):
    """An open dropdown's content, past its <filter>."""
    return [n for n in dropdown.nested if n.vdom_name != b"filter"]


def _now_us() -> int:
    return int(time.time() * 1_000_000)


def _preset(picker, name: str):
    return next(p for p in _at(picker, "presets").nested if p.tag.attr("name") == name)


def _at(journalist, path: str):
    node = journalist
    for name in path.split("/"):
        node = next(n for n in node.nested if n.tag.attr("name") == name)
    return node


def _on(group) -> list[str]:
    return [c.tag.attr("title") for c in group.nested if c.tag.attr("on") == "1"]


def _lines(n: int) -> tuple[Line, ...]:
    return tuple(Line(f"c{i}", {"ts": str(1000 + i), "msg": f"m{i}"}) for i in range(n))


def _sized(screen, source, journalist) -> ScrollNinja:
    ninja = journalist.on_focus()
    _send(ninja, screen, Viewport(5))
    _send(ninja, source, Window((), at_head=True, at_end=True))
    return ninja


def _dropdown_open(journalist, screen, name: str):
    """A click on a closed dropdown's button node opens it."""
    dropdown = _at(journalist, f"bar/{name}")
    if dropdown.tag.attr("open") != "1":
        _send(journalist, screen, CLICK(dropdown))
    return dropdown


def _tab(journalist, screen, index: int):
    tabs = _at(journalist, "bar/source/tabs")
    _send(journalist, screen, CLICK(tabs.nested[index]))


def test_closed_dropdowns_hold_no_content_and_the_summaries_still_show():
    screen, source, census, journalist = _open()
    with journalist:
        bar = _at(journalist, "bar")
        assert [d.nested for d in bar.nested if d.vdom_name == b"dropdown"] == [[]] * 9
        assert [_at(journalist, f"bar/{n}").tag.attr("summary") for n in ("channel", "prio", "boot", "source", "excluded", "fields")] == [
            "Default", "all", "all boots", "all", "0", "0"]
        assert journalist.tag.attr("view") == ""
        assert {type(p).__name__ for p in source.posted} == {"Open"}, "the dropdown's values come with the census's Counts"
        assert any(isinstance(p, Subscribe) for p in census.posted)


def test_the_page_gets_the_number_of_machines_and_follows_a_new_one():
    screen, source, census, journalist = _open()
    with journalist:
        _send(journalist, census, replace(_counts({}), machines=frozenset({"stem"})))
        assert journalist.tag.attr("machines") == "1"
        _send(journalist, census, replace(_counts({}), machines=frozenset({"stem", "iris"})))
        assert journalist.tag.attr("machines") == "2"


def test_opening_one_dropdown_closes_the_other_and_drops_its_content():
    screen, source, census, journalist = _open()
    with journalist:
        prio = _dropdown_open(journalist, screen, "prio")
        assert prio.tag.attr("open") == "1" and len(_content(prio)[0].nested) == 8
        boot = _dropdown_open(journalist, screen, "boot")
        assert (prio.tag.attr("open"), prio.nested) == ("0", [])
        assert boot.tag.attr("open") == "1"
        _send(journalist, screen, CLICK(boot))
        assert (boot.tag.attr("open"), boot.nested) == ("0", []), "a click on an open dropdown closes it"


def test_the_help_opens_by_its_button_with_the_running_model_the_security_and_the_author():
    screen, source, census, journalist = _open()
    with journalist:
        assert _at(journalist, "bar/help").tag.attr("accel") == "?"
        help_ = _at(_dropdown_open(journalist, screen, "help"), "help")
        sections = [s.tag.attr("name") for s in help_.nested if s.vdom_name == b"section"]
        assert sections[:2] == ["llm", "running"] and "security" in sections
        assert [point.tag.attr("href") for point in _at(help_, "llm").nested if point.tag.attr("href")] == ["view.md", "view.md?open=manual", "AgentWorkflow.md"]
        assert help_.xpath('about/line[@name="version"]').tag.attr("text") == compose_version_line()
        assert any("Oleg Deomidoff" in line.tag.attr("text") for line in _at(help_, "about").nested)
        _dropdown_open(journalist, screen, "prio")
        assert _at(journalist, "bar/help").nested == []


def test_a_public_release_has_no_link_to_the_workflow_page(monkeypatch, tmp_path):
    monkeypatch.setattr("journalist.journalist.WORKFLOW_TEMPLATE", tmp_path / "AgentWorkflow.md.j2")
    llm = _at(_build_help_window(), "llm")
    assert [point.tag.attr("href") for point in llm.nested if point.tag.attr("href")] == ["view.md", "view.md?open=manual"]


def test_the_backdrop_exists_only_while_a_dropdown_is_open_and_a_click_on_it_closes():
    screen, source, census, journalist = _open()
    with journalist:
        assert [n.vdom_name for n in journalist.nested].count(b"backdrop") == 0
        prio = _dropdown_open(journalist, screen, "prio")
        backdrop = _at(journalist, "backdrop")
        _send(journalist, screen, CLICK(backdrop))
        assert (prio.tag.attr("open"), prio.nested) == ("0", [])
        assert [n.vdom_name for n in journalist.nested].count(b"backdrop") == 0


def test_a_priority_click_requeries_with_that_level():
    screen, source, census, journalist = _open()
    with journalist:
        _sized(screen, source, journalist)
        levels = _content(_dropdown_open(journalist, screen, "prio"))[0]
        _send(journalist, screen, CLICK(levels.nested[3]))
        assert source.posted[-1] == Tail(Query(range(4), False, frozenset(), frozenset(), False, 0, 0, (), False), 15)
        assert _on(levels) == ["emerg", "alert", "crit", "err"]
        assert _at(journalist, "bar/prio").tag.attr("summary") == "err and above"


def test_a_boot_choice_requeries_and_closes_its_list():
    screen, source, census, journalist = _open()
    with journalist:
        _sized(screen, source, journalist)
        boot = _dropdown_open(journalist, screen, "boot")
        _send(journalist, screen, CLICK(boot.nested[0].nested[0]))
        assert source.posted[-1].query.this_boot is True
        assert (boot.tag.attr("open"), boot.nested, boot.tag.attr("summary")) == ("0", [], "this boot")


def test_source_values_show_for_the_open_tab_only_sorted_by_title():
    screen, source, census, journalist = _open()
    with journalist:
        _sized(screen, source, journalist)
        _send(journalist, census, _counts(_listed(_SYSTEMD_UNIT=("b.service", "A & c.service"), SYSLOG_FACILITY=("9", "0"))))
        dropdown = _dropdown_open(journalist, screen, "source")
        assert [o.tag.attr("title") for o in _content(dropdown)[1].nested] == ["A & c.service", "b.service"]
        filter_node = dropdown.nested[0]
        _tab(journalist, screen, 2)
        assert [n.tag.attr("name") for n in dropdown.nested] == ["filter", "tabs", "SYSLOG_FACILITY"]
        assert dropdown.nested[0] is filter_node, "a rebuild keeps the filter node: its typed text lives on it"
        assert _on(_content(dropdown)[0]) == ["facility"]
        assert [o.tag.attr("title") for o in _content(dropdown)[1].nested] == ["cron (9)", "kern (0)"]
        _send(journalist, screen, CLICK(_content(dropdown)[1].nested[0]))
        assert source.posted[-1].query.picks == frozenset({("SYSLOG_FACILITY", "9")})
        assert dropdown.tag.attr("summary") == "facility 1"


def test_a_shape_of_five_values_is_one_row_that_filters_nothing_a_filter_value_has_its_own_row():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = _sized(screen, source, journalist)
        units = ("a.service", "session-2.scope", "session-10.scope", "session-3.scope", "session-4.scope",
                 "session-5.scope", "zz.service")
        _send(journalist, census, _counts(_listed(_SYSTEMD_UNIT=units)))
        dropdown = _dropdown_open(journalist, screen, "source")
        rows = _content(dropdown)[1]
        _visible(screen, rows, 0, 10)
        assert [o.tag.attr("title") for o in rows.nested] == ["a.service", "session-*.scope (5)", "zz.service"]
        group = rows.nested[1]
        assert group.tag.attr("kind") == "group" and group.tag.attr("value") == "session-*.scope"
        tally = {("now", 6, "", ""): 9, ("now", 6, "_SYSTEMD_UNIT", "session-2.scope"): 4,
                 ("now", 6, "_SYSTEMD_UNIT", "session-3.scope"): 5}
        _send(journalist, census, _counts(tally | _listed(_SYSTEMD_UNIT=units)))
        assert group.tag.attr("count") == "14", "the folded values' lines, summed, the other boot's five among them"
        posted = len(source.posted)
        _send(journalist, screen, CLICK(group))
        assert len(source.posted) == posted and dropdown.tag.attr("open") == "1", "no pick, no requery"
        _send(journalist, screen, Pick("filter", "_SYSTEMD_UNIT", "session-3.scope"))
        assert source.posted[-1].query.picks == frozenset({("_SYSTEMD_UNIT", "session-3.scope")})
        rows = _content(dropdown)[1]
        _visible(screen, rows, 0, 10)
        assert [(o.tag.attr("title"), o.tag.attr("on")) for o in rows.nested] == [
            ("a.service", "0"), ("session-*.scope (5)", "0"), ("session-3.scope", "1"), ("zz.service", "0")]
        _send(ninja, source, Window((), at_head=True, at_end=True))
        _send(journalist, screen, CLICK(rows.nested[2]))
        assert source.posted[-1].query.picks == frozenset(), "clicked in the list: dropped again"


def test_star_variable_parts_stars_a_template_instance_digits_and_long_hex():
    assert star_variable_parts("session-10.scope") == "session-*.scope"
    assert star_variable_parts("systemd-coredump@4-1234-0.service") == "systemd-coredump@*.service"
    assert star_variable_parts("user@1000.service") == "user@*.service"
    assert star_variable_parts("run-r3f2a9c1d0e4b5a6c7d8e9f0a1b2c3d4e.scope") == "run-r*.scope"
    assert star_variable_parts("docker-0123abcdef.scope") == "docker-*.scope"
    assert star_variable_parts("cafe.service") == "cafe.service", "a short hex-letter word stays"
    assert star_variable_parts("sshd.service") == "sshd.service"


def test_four_of_a_shape_stay_rows_of_their_own_facilities_never_fold():
    screen, source, census, journalist = _open()
    with journalist:
        _sized(screen, source, journalist)
        units = ("user@1.service", "user@2.service", "user@3.service", "user@4.service")
        _send(journalist, census, _counts(_listed(_SYSTEMD_UNIT=units, SYSLOG_FACILITY=("0", "1", "2", "3", "4", "9"))))
        dropdown = _dropdown_open(journalist, screen, "source")
        rows = _content(dropdown)[1]
        _visible(screen, rows, 0, 10)
        assert [o.tag.attr("title") for o in rows.nested] == list(units)
        _tab(journalist, screen, 2)
        rows = _content(dropdown)[1]
        _visible(screen, rows, 0, 10)
        assert len(rows.nested) == 6 and not any(o.tag.attr("kind") for o in rows.nested)


def test_two_shapes_fold_into_two_rows_each_counting_its_own_values():
    screen, source, census, journalist = _open()
    with journalist:
        _sized(screen, source, journalist)
        dumps = tuple(f"systemd-coredump@{n}-{n * 7}-0.service" for n in range(5))
        users = tuple(f"user@{1000 + n}.service" for n in range(6))
        _send(journalist, census, _counts(_listed(_SYSTEMD_UNIT=("a.service", *dumps, *users))))
        dropdown = _dropdown_open(journalist, screen, "source")
        rows = _content(dropdown)[1]
        _visible(screen, rows, 0, 10)
        assert [o.tag.attr("title") for o in rows.nested] == [
            "a.service", "systemd-coredump@*.service (5)", "user@*.service (6)"]
        tally = {("now", 6, "", ""): 30, ("now", 6, "_SYSTEMD_UNIT", dumps[0]): 2,
                 ("now", 6, "_SYSTEMD_UNIT", dumps[4]): 3, ("now", 6, "_SYSTEMD_UNIT", users[1]): 7}
        _send(journalist, census, _counts(tally | _listed(_SYSTEMD_UNIT=("a.service", *dumps, *users))))
        assert [o.tag.attr("count") for o in rows.nested[1:]] == ["10", "13"], "the other boot's line of each value among them"


def test_the_source_list_holds_nodes_only_around_the_rows_on_screen_and_the_server_filters_it():
    screen, source, census, journalist = _open()
    with journalist:
        _sized(screen, source, journalist)
        lettered = str.maketrans("0123456789", "ghijklmnop")  # digits would fold into one svc* row
        names = tuple(f"svc{n:05}".translate(lettered) for n in range(10_000))
        _send(journalist, census, _counts(_listed(SYSLOG_IDENTIFIER=names)))
        dropdown = _dropdown_open(journalist, screen, "source")
        _tab(journalist, screen, 1)
        rows = _content(dropdown)[1]
        assert (len(rows.nested), rows.tag.attr("total")) == (2, "10000"), "before the view measures: two rows"
        _visible(screen, rows, 5000, 20)
        assert len(rows.nested) == 40 and rows.tag.attr("first") == "4990"
        assert rows.nested[10].tag.attr("title") == "svcglggg"
        _send(journalist, screen, VALUE(target=[dropdown.nested[0]], value="SVCGGH"))
        rows = _content(dropdown)[1]
        assert rows.tag.attr("total") == "100" and [o.tag.attr("title") for o in rows.nested][:2] == ["svcgghgg", "svcgghgh"]
        assert len(rows.nested) == 40 and rows.tag.attr("first") == "0", "a new list at its top, the fit the view reported"
        _send(journalist, screen, VALUE(target=[dropdown.nested[0]], value=""))
        assert _content(dropdown)[1].tag.attr("total") == "10000"


def test_counts_follow_the_boot_and_priority_choice_in_the_open_dropdown():
    screen, source, census, journalist = _open()
    with journalist:
        _sized(screen, source, journalist)
        _send(journalist, census, _counts(_listed(_SYSTEMD_UNIT=("a.service",))))
        unit = _content(_dropdown_open(journalist, screen, "source"))[1].nested[0]
        assert unit.tag.attr("count") == "1", "another boot's line"
        _send(journalist, screen, CLICK(_dropdown_open(journalist, screen, "boot").nested[0].nested[0]))
        unit = _content(_dropdown_open(journalist, screen, "source"))[1].nested[0]
        assert unit.tag.attr("count") == "0", "listed from another boot: none in this one"
        tally = {
            ("now", 3, "", ""): 2, ("now", 3, "_SYSTEMD_UNIT", "a.service"): 2,
            ("now", 6, "", ""): 5, ("now", 6, "_SYSTEMD_UNIT", "a.service"): 5,
            ("old", 6, "", ""): 7, ("old", 6, "_SYSTEMD_UNIT", "a.service"): 7,
        }
        _send(journalist, census, _counts(tally, progress=0.34, oldest_us=1_789_000_000_000_000))
        assert unit.tag.attr("count") == "7"
        assert _at(journalist, "bar/source").tag.attr("progress") == "34%"
        assert _at(journalist, "bar/position").tag.attr("progress") == "34"
        picker = _dropdown_open(journalist, screen, "time").nested[0]
        assert _at(picker, "times/from_label").tag.attr("title") == "from Sep 10 2026 (oldest)", "the census's oldest line, in UTC"
        levels = _content(_dropdown_open(journalist, screen, "prio"))[0]
        assert levels.nested[6].tag.attr("count") == "5"
        _send(journalist, screen, CLICK(levels.nested[3]))
        unit = _content(_dropdown_open(journalist, screen, "source"))[1].nested[0]
        assert unit.tag.attr("count") == "2"


def test_a_new_pick_turns_filtered_on_the_chip_switches_it_and_the_last_pick_leaving_turns_it_off():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = _sized(screen, source, journalist)
        _send(journalist, screen, Pick("filter", "SYSLOG_IDENTIFIER", "sshd"))
        query = source.posted[-1].query
        assert query.picks == frozenset({("SYSLOG_IDENTIFIER", "sshd")}) and query.filtered
        chip = _at(journalist, "bar/mode").nested[0]
        assert (chip.tag.attr("title"), chip.tag.attr("on")) == ("only filtered (1)", "1")
        _send(ninja, source, Window((), at_head=True, at_end=True))
        _send(journalist, screen, CLICK(chip))
        assert not source.posted[-1].query.filtered and chip.tag.attr("on") == "0"
        _send(ninja, source, Window((), at_head=True, at_end=True))
        _send(journalist, screen, Pick("exclude", "SYSLOG_IDENTIFIER", "sshd"))
        assert source.posted[-1].query.picks == frozenset() and not source.posted[-1].query.filtered


def test_a_pick_on_any_journal_field_filters_by_it():
    screen, source, census, journalist = _open()
    with journalist:
        _sized(screen, source, journalist)
        _send(journalist, screen, Pick("filter", "_SYSTEMD_USER_UNIT", "syncd.service"))
        query = source.posted[-1].query
        assert query.picks == frozenset({("_SYSTEMD_USER_UNIT", "syncd.service")}) and query.filtered


def test_the_fields_dropdown_lists_only_picks_on_other_fields_and_a_click_removes_one():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = _sized(screen, source, journalist)
        for field, value in (("SYSLOG_IDENTIFIER", "sshd"), ("_UID", "1000"), ("_COMM", "sshd")):
            _send(journalist, screen, Pick("filter", field, value))
            _send(ninja, source, Window((), at_head=True, at_end=True))
        fields = _dropdown_open(journalist, screen, "fields")
        assert fields.tag.attr("summary") == "2"
        opts = _content(fields)[0].nested
        assert [(o.tag.attr("title"), o.tag.attr("on"), o.tag.attr("count")) for o in opts] == [
            ("_COMM: sshd", "1", None), ("_UID: 1000", "1", None)], "no count: the census tallies the source fields only"
        _send(journalist, screen, CLICK(opts[0]))
        query = source.posted[-1].query
        assert query.picks == frozenset({("SYSLOG_IDENTIFIER", "sshd"), ("_UID", "1000")}) and query.filtered
        assert [o.tag.attr("title") for o in _content(fields)[0].nested] == ["_UID: 1000"]
        assert fields.tag.attr("summary") == "1" and fields.tag.attr("open") == "1"


def test_the_source_dropdown_opens_on_the_tab_with_picks_and_clear_drops_them_all():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = _sized(screen, source, journalist)
        _send(journalist, screen, Pick("filter", "SYSLOG_IDENTIFIER", "sshd"))
        _send(ninja, source, Window((), at_head=True, at_end=True))
        dropdown = _dropdown_open(journalist, screen, "source")
        tabs = _at(journalist, "bar/source/tabs").nested
        assert [t.tag.attr("title") for t in tabs] == ["unit", "identifier", "facility", "Clear 1"]
        assert [t.tag.attr("on") for t in tabs] == ["0", "1", "0", "0"], "the identifier tab: its pick shows"
        assert tabs[3].tag.attr("accel") == "F4", "F6 is the dropdown's own key"
        _send(journalist, screen, CLICK(tabs[3]))
        query = source.posted[-1].query
        assert query.picks == frozenset() and not query.filtered, "clear: every pick gone, filtered off"
        assert tabs[3].tag.attr("title") == "Clear 0"
        assert dropdown.tag.attr("open") == "1", "the dropdown stays open"


def test_an_exclusion_shows_in_both_dropdowns_and_a_click_in_the_excluded_one_removes_it():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = _sized(screen, source, journalist)
        _send(journalist, census, _counts(_listed(SYSLOG_IDENTIFIER=("sshd",))))
        _send(journalist, screen, Pick("exclude", "SYSLOG_IDENTIFIER", "sshd"))
        assert source.posted[-1].query.excludes == frozenset({("SYSLOG_IDENTIFIER", "sshd")})
        _dropdown_open(journalist, screen, "source")
        _tab(journalist, screen, 1)
        assert _content(_at(journalist, "bar/source"))[1].nested[0].tag.attr("on") == "x"
        excluded = _dropdown_open(journalist, screen, "excluded")
        assert [o.tag.attr("title") for o in _content(excluded)[0].nested] == ["identifier: sshd"]
        assert excluded.tag.attr("summary") == "1"
        _send(ninja, source, Window((), at_head=True, at_end=True))
        _send(journalist, screen, CLICK(_content(excluded)[0].nested[0]))
        assert source.posted[-1].query.excludes == frozenset()
        assert _content(excluded)[0].nested == []


def test_a_range_requeries_closes_the_calendar_and_the_view_names_it():
    screen, source, census, journalist = _open()
    with journalist:
        _sized(screen, source, journalist)
        when = _dropdown_open(journalist, screen, "time")
        picker = when.nested[0]
        assert picker.vdom_name == b"rangepicker"
        _send(journalist, screen, CLICK(_preset(picker, "1h")))
        since = source.posted[-1].query.since_us
        assert abs(since - (_now_us() - 3_600_000_000)) < 5_000_000 and source.posted[-1].query.until_us == 0
        assert (when.tag.attr("since"), when.tag.attr("open"), when.nested) == (str(since), "0", [])
        assert journalist.tag.attr("view").startswith("since=")
        assert journalist.tag.attr("live") == "1", "no end bound: live"
        picker = _dropdown_open(journalist, screen, "time").nested[0]
        earlier = [d for d in _at(picker, "months/m0").nested if d.tag.attr("pickable") == "1"]
        for day in (earlier[0], earlier[1], _at(picker, "actions/apply")):
            _send(journalist, screen, CLICK(day))
        assert journalist.tag.attr("live") == "0", "an end bound in the past: nothing new can arrive"


def test_the_url_query_and_start_reach_the_ninja():
    screen = Screen(b'<screen id="t">')
    source, census, thread = _Posts(), _Posts(), _PageThread()
    query = Query(range(4), False, frozenset(), frozenset(), False, 0, 0, (), False)
    journalist = Journalist(screen, source, census, thread, query, "t:5", *CHANNEL_ARGS, parent_vdom=screen.vdom)
    with journalist:
        journalist.on_focus().safe_send(screen, Viewport(4))
        assert source.posted[-1] == Seek(query, "t:5", 12)
        assert journalist.tag.attr("view") == "prio=err"
        assert _at(journalist, "bar/md").tag.attr("href") == "view.md?prio=err"


def test_the_markdown_link_of_the_default_view_has_no_query():
    screen, source, census, journalist = _open()
    with journalist:
        _sized(screen, source, journalist)
        assert _at(journalist, "bar/md").tag.attr("href") == "view.md"


def test_the_census_gets_the_top_line_one_request_at_a_time():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = journalist.on_focus()
        _send(ninja, screen, Viewport(2))
        _send(ninja, source, Window(_lines(5), at_head=False, at_end=True))
        requests = [p for p in census.posted if isinstance(p, Where)]
        assert [a.ts_us for a in requests] == [1003]
        _send(ninja, screen, Scroll(-1, 1))
        assert len([p for p in census.posted if isinstance(p, Where)]) == 1, "one ask in flight"
        _send(journalist, census, Position(40, 100))
        assert [p.ts_us for p in census.posted if isinstance(p, Where)] == [1003, 1002]
        position = _at(journalist, "bar/position")
        assert (position.tag.attr("before"), position.tag.attr("total")) == ("40", "100")
        _send(journalist, census, Position(41, 101))
        _send(journalist, census, _counts({}, boot="", progress=0.5))
        assert [p.ts_us for p in census.posted if isinstance(p, Where)] == [1003, 1002, 1002], \
            "a census publish asks again for the same top"


def test_a_row_click_requests_its_entry_shows_every_field_and_a_second_click_closes_it():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = journalist.on_focus()
        _send(ninja, screen, Viewport(2))
        _send(ninja, source, Window(_lines(5), at_head=False, at_end=True))
        row = ninja.nested[1]
        _send(journalist, screen, CLICK(row))
        assert isinstance(source.posted[-1], Entry) and source.posted[-1].cursor == "c1"
        _send(journalist, source, Entry("other", fields=(EntryField("MESSAGE", "stale", True),)))
        assert row.nested == [], "a stale answer is dropped"
        # a message as programs log it: a tab between columns, a trace over several lines
        message = "EXIT\tNO_ERROR\nTraceback (most recent call last):\n  File \"x.py\", line 1"
        _send(journalist, source, Entry("c1", fields=(EntryField("MESSAGE", message, False), EntryField("_PID", "7", True))))
        detail = row.nested[0]
        assert detail.vdom_name == b"detail"
        shown = [(f.tag.attr("name"), html.unescape(f.nested[0].text.decode())) for f in detail.nested[:-1]]
        assert shown == [("MESSAGE", message), ("_PID", "7")]
        assert [f.tag.attr("pick") for f in detail.nested[:-1]] == ["0", "1"], "a pickable field's name picks"
        assert detail.nested[-1].vdom_name == b"close"
        posted_before = len(source.posted)
        _send(journalist, screen, CLICK(ninja.nested[2]))
        assert row.nested == [], "a click outside the open detail closes it"
        assert len(source.posted) == posted_before, "and opens nothing"
        _send(journalist, screen, CLICK(ninja.nested[2]))
        _send(journalist, source, Entry("c2", fields=(EntryField("MESSAGE", "two", True),)))
        assert ninja.nested[2].nested[0].vdom_name == b"detail", "the next click opens a line"
        prio = _at(journalist, "bar/prio")
        _send(journalist, screen, CLICK(prio))
        assert ninja.nested[2].nested == [] and prio.tag.attr("open") == "1", "a bar click closes it and still acts"
        _send(journalist, screen, CLICK(_at(journalist, "backdrop")))
        assert [n.vdom_name for n in journalist.nested].count(b"backdrop") == 0
        _send(journalist, screen, CLICK(ninja.nested[3]))
        _send(journalist, source, Entry("c3", fields=(EntryField("MESSAGE", "three", True),)))
        close = ninja.nested[3].nested[0].nested[-1]
        _send(journalist, screen, CLICK(close))
        assert ninja.nested[3].nested == [], "the window's close button closes it"


def test_a_catalogued_line_shows_its_explanation_first_in_the_detail():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = journalist.on_focus()
        _send(ninja, screen, Viewport(2))
        _send(ninja, source, Window(_lines(5), at_head=False, at_end=True))
        row = ninja.nested[1]
        _send(journalist, screen, CLICK(row))
        # a real catalog entry is many lines: Subject, Defined-By, Support, then prose
        catalog = "Subject: Unit failed\nDefined-By: systemd\n\nUnit backup.service has failed.\n\tThe result is failed."
        _send(journalist, source, Entry("c1", fields=(EntryField("MESSAGE", "unit failed", True),), catalog=catalog))
        detail = row.nested[0]
        assert [n.vdom_name for n in detail.nested] == [b"catalog", b"field", b"close"]
        assert [html.unescape(t.text.decode()) for t in detail.nested[0].nested] == [catalog]


def test_escape_closes_the_detail_and_the_open_dropdown():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = journalist.on_focus()
        _send(ninja, screen, Viewport(2))
        _send(ninja, source, Window(_lines(5), at_head=False, at_end=True))
        prio = _dropdown_open(journalist, screen, "prio")
        _send(journalist, screen, CLICK(ninja.nested[1]))
        _send(journalist, source, Entry("c1", fields=(EntryField("MESSAGE", "x", True),)))
        assert ninja.nested[1].nested and prio.tag.attr("open") == "1"
        escape = KEY(code="Escape", key="Escape", mods="", seq=1, version=0, screen=screen, target=ninja,
                     thread=_Posts(), _done=[])
        _send(ninja, screen, escape)
        assert ninja.nested[1].nested == [] and prio.tag.attr("open") == "0"
        assert escape._done == [True]


def test_a_refill_that_drops_the_row_takes_the_detail_with_it():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = journalist.on_focus()
        _send(ninja, screen, Viewport(2))
        _send(ninja, source, Window(_lines(5), at_head=False, at_end=True))
        row = ninja.nested[0]
        _send(journalist, screen, CLICK(row))
        _send(journalist, source, Entry("c0", fields=(EntryField("MESSAGE", "x", True),)))
        assert row.nested[0].vdom_name == b"detail"
        _send(ninja, source, Appended())
        _send(ninja, source, Window(tuple(Line(f"c{i}", {"ts": str(1000 + i)}) for i in range(1, 6)),
                                       at_head=False, at_end=True))
        assert row.parent_vdom is None


def test_a_search_requeries_and_a_bad_regex_is_shown_on_the_field():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = _sized(screen, source, journalist)
        _send(journalist, screen, Search("fail(ed|ure"))
        assert (source.posted[-1].query.greps, source.posted[-1].query.grep_regex) == (("fail(ed|ure",), False)
        field = _at(journalist, "searchbar/search")
        _send(ninja, source, Window((), at_head=True, at_end=True))
        posted_before = len(source.posted)
        _send(journalist, screen, CLICK(_at(journalist, "searchbar/search/regex")))
        assert len(source.posted) == posted_before and field.tag.attr("error"), "as a regex it does not compile: refused"
        assert field.tag.attr("regex") == "0"
        _send(journalist, screen, Search("fail(ed|ure)"))
        _send(ninja, source, Window((), at_head=True, at_end=True))
        _send(journalist, screen, CLICK(_at(journalist, "searchbar/search/regex")))
        assert source.posted[-1].query.grep_regex and field.tag.attr("regex") == "1" and field.tag.attr("error") == ""
        assert "re=1" in journalist.tag.attr("view")
        _send(ninja, source, Window((), at_head=True, at_end=True))
        _send(journalist, screen, Search("a(b", literal=True))
        query = source.posted[-1].query
        assert (query.greps, query.grep_regex) == (("a(b",), False), "a selection's text: searched as is"
        assert field.tag.attr("text") == "a(b" and field.tag.attr("regex") == "0" and field.tag.attr("error") == ""


def test_the_search_bars_ram_switch_turns_it_off_and_alone_shows_the_ram(tmp_path, monkeypatch):
    monkeypatch.setattr(ram_index, "RAM_CHOICE_PATH", tmp_path / "ram-search")
    index = RamIndex(Budget(1 << 30, "auto"))
    index.state = IndexState.WHOLE  # built: no progress tick to arm
    screen, source, census, journalist = _open_with(index)
    with journalist:
        ninja = _sized(screen, source, journalist)
        _fkey(screen, "F3")
        switch = _at(journalist, "searchbar/ram")
        assert switch.tag.attr("title") == "RAM on 0 MiB" and switch.parent_vdom.nested[-1] is switch, "the search bar's last"
        _send(journalist, screen, CLICK(switch))
        assert not source.index.enabled and not ram_index.read_ram_choice()
        assert switch.tag.attr("title") == "RAM off" and "every line is read" in switch.tag.attr("tip")
        assert _at(journalist, "bar/find").tag.attr("title") == "Search"


def test_a_buttons_hover_text_names_every_value_it_stands_for():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = _sized(screen, source, journalist)
        tip = lambda path: _at(journalist, path).tag.attr("tip")
        assert tip("bar/source").startswith("Every unit") and tip("bar/excluded").startswith("Nothing is hidden")
        for pick in (
            Pick("filter", "SYSLOG_IDENTIFIER", "sshd"),
            Pick("filter", "_SYSTEMD_UNIT", "cron.service"),
            Pick("filter", "_PID", "7"),
            Pick("exclude", "SYSLOG_IDENTIFIER", "sudo"),
        ):
            _send(journalist, screen, pick)
            _send(ninja, source, Window((), at_head=True, at_end=True))
        assert tip("bar/source") == "identifier: sshd; unit: cron.service."
        assert (tip("bar/fields"), tip("bar/excluded")) == ("_PID: 7.", "Hidden: identifier: sudo.")
        chip = _at(journalist, "bar/mode").nested[0]
        _send(journalist, screen, CLICK(chip))
        assert chip.tag.attr("tip") == "Off, every line shows. On, only: _PID: 7; identifier: sshd; unit: cron.service."
        assert tip("bar/source").endswith("Not applied now: F7 is off.")


def test_page_and_home_end_move_the_lines_with_the_focus_on_the_bar():
    screen, source, census, journalist = _open()
    lines = lambda name, n: tuple(Line(f"{name}{i}", {"ts": str(i), "msg": ""}) for i in range(n))
    with journalist:
        ninja = _sized(screen, source, journalist)
        screen.keyboard.focus(_at(journalist, "bar/prio"))
        home = _key(screen, journalist, "Home")
        _send(journalist, screen, home)
        assert isinstance(source.posted[-1], Head), "Home: the oldest lines"
        _send(ninja, source, Window(lines("h", 15), at_head=True, at_end=False))
        assert home._done == [True], "done once they show"
        _send(journalist, screen, _key(screen, journalist, "End"))
        assert isinstance(source.posted[-1], Tail)
        _send(ninja, source, Window(lines("c", 15), at_head=False, at_end=True))
        top = ninja.tag.attr("at")
        _send(journalist, screen, _key(screen, journalist, "PageUp"))
        assert ninja.tag.attr("at") != top, "PageUp: a page back"
        assert screen.keyboard.focused is _at(journalist, "bar/prio"), "the focus stays where it was"


def test_escape_with_nothing_open_closes_the_search_and_a_read_in_progress_is_cancelled():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = _sized(screen, source, journalist)
        _send(journalist, screen, Search("zzz"))
        assert source.posted[-1].query.greps == ("zzz",) and ninja.tag.attr("fetching") == "1", "the search still reading"
        _send(ninja, screen, _key(screen, ninja, "Escape"))
        assert source.posted[-1] == Cancel() and "searchbar" not in [n.tag.attr("name") for n in journalist.nested]
        _send(ninja, source, Cancelled())
        assert source.posted[-1].query.greps == (), "the cleared query read next"


def test_the_search_bar_opens_by_button_or_typing_and_closing_clears_the_search():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = _sized(screen, source, journalist)
        names = lambda: [n.tag.attr("name") for n in journalist.nested]
        assert "searchbar" not in names()
        find = _at(journalist, "bar/find")
        _send(journalist, screen, CLICK(find))
        assert names().index("searchbar") == names().index("bar") + 1 and find.tag.attr("on") == "1"
        _send(journalist, screen, Search("oops"))
        assert source.posted[-1].query.greps == ("oops",)
        _send(ninja, source, Window((), at_head=True, at_end=True))
        _send(journalist, screen, CLICK(find))
        assert "searchbar" not in names() and source.posted[-1].query.greps == (), "closing clears it"
        _send(ninja, source, Window((), at_head=True, at_end=True))
        typed = KEY(code="KeyE", key="e", mods="", seq=1, version=0, screen=screen, target=ninja, thread=_Posts(), _done=[])
        _send(ninja, screen, typed)
        assert "searchbar" in names() and typed._done == [True]
        assert _at(journalist, "searchbar/search").tag.attr("draft") == "1:e"
        _send(ninja, screen, KEY(code="KeyR", key="r", mods="", seq=2, version=0, screen=screen, target=ninja, thread=_Posts(), _done=[]))
        assert _at(journalist, "searchbar/search").tag.attr("draft") == "2:er", "every key so far: the page may not have read the last"
        _send(journalist, screen, Search(""))
        assert "searchbar" not in names(), "Esc in the field (an empty search) closes it"
        _send(journalist, screen, CLICK(find))
        assert _at(journalist, "searchbar/search").tag.attr("draft") == "", "a reopened bar does not retype it"
        _send(journalist, screen, Search("oops"))
        _send(ninja, source, Window((), at_head=True, at_end=True))
        _send(journalist, screen, CLICK(_at(journalist, "searchbar/search/close")))
        assert "searchbar" not in names() and source.posted[-1].query.greps == (), "the [x] closes and clears it"


def test_an_f_key_clicks_its_bar_button():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = _sized(screen, source, journalist)
        screen.keyboard.focus(ninja)
        press = lambda name: _fkey(screen, name)  # noqa: E731
        press("F3")
        assert _at(journalist, "bar/find").tag.attr("on") == "1" and _at(journalist, "searchbar/search"), "F3 opens the search"
        press("F3")
        assert _at(journalist, "bar/find").tag.attr("on") == "0", "and closes it"
        press("F4")
        assert _at(journalist, "bar/prio").tag.attr("open") == "1"
        press("F3")
        assert _at(journalist, "bar/prio").tag.attr("open") == "0" and _at(journalist, "bar/find").tag.attr("on") == "1", (
            "the search opening closes the open dropdown")
        press("F3")
        press("F5")
        press("F1")
        assert _at(journalist, "bar/time").tag.attr("open") == "0" and _at(journalist, "bar/find").tag.attr("on") == "0", (
            "in the time picker F1 is its own: last 15 min, the search left closed")
        assert source.posted[-1].query.since_us > 0
        _send(ninja, source, Window((), at_head=True, at_end=True))
        press("F4")
        assert _at(journalist, "bar/prio").tag.attr("open") == "1"
        press("F6")
        assert _at(journalist, "bar/prio").tag.attr("open") == "0" and _at(journalist, "bar/source").tag.attr("open") == "1"
        press("F6")
        assert _at(journalist, "bar/source").tag.attr("open") == "0", "the same key closes it, as a second click does"
        press("F7")
        assert source.posted[-1].query.filtered


def test_the_histogram_requests_the_census_scope_and_writes_only_the_runs_that_changed():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = _sized(screen, source, journalist)
        requests = lambda: [p for p in census.posted if isinstance(p, Histogram)]
        assert len(requests()) == 1 and requests()[0].priorities == range(8)
        histogram = _at(journalist, "histogram")
        tape = histogram.nested[0]
        _send(journalist, census, Buckets(6000, 120, ((1, 0, 5), (0, 2, 0))))
        assert histogram.tag.attr("step") == "120" and list(tape._columns["_time"]) == [6000.0, 6120.0]
        stamps = list(tape._stamp)
        _send(journalist, census, _counts({}, boot=""))
        assert len(requests()) == 2, "a census publish re-asks"
        _send(journalist, census, Buckets(6000, 120, ((1, 0, 5), (0, 3, 0))))
        assert list(tape._columns["warning"]) == [0, 3] and tape._stamp[0] == stamps[0], "the unchanged run is not rewritten"
        picker = _dropdown_open(journalist, screen, "time").nested[0]
        _send(journalist, screen, CLICK(_preset(picker, "7d")))
        assert requests()[-1].since_us == source.posted[-1].query.since_us > 0
        _send(journalist, census, Buckets(540, 60, ((4, 0, 0),)))
        assert list(tape._columns["_time"]) == [540.0], "a new grid replaces every run"


def test_a_click_on_the_histogram_seeks_the_lines_to_its_time():
    screen, source, census, journalist = _open()
    with journalist:
        _sized(screen, source, journalist)
        _send(journalist, screen, Jump(123_000_000))
        assert source.posted[-1] == Seek(source.posted[-1].query, "p:123000000", 15)


def _key(screen, target, name):
    return KEY(code=name, key=name, mods="", seq=1, version=0, screen=screen, target=target, thread=_Posts(), _done=[])


def test_f4_focuses_the_current_priority_and_enter_applies_it_closes_and_hands_focus_back():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = _sized(screen, source, journalist)
        keyboard = screen.keyboard
        keyboard.focus(journalist)
        assert keyboard.focused is ninja
        _fkey(screen, "F4")
        prio = _at(journalist, "bar/prio")
        assert keyboard.focused is prio, "the opened dropdown: the browser enters it"
        keyboard.focus(next(o for o in _content(prio)[0].nested if o.tag.attr("value") == "3"))  # KeyNav's move
        enter = _key(screen, journalist, "Enter")
        _send(journalist, screen, enter)
        assert source.posted[-1].query.priorities == range(4) and enter._done == [True]
        assert _at(journalist, "bar/prio").tag.attr("open") == "0" and keyboard.focused is _at(journalist, "bar/prio")
        _send(journalist, screen, _key(screen, journalist, "Escape"))
        assert keyboard.focused is ninja, "Escape with nothing open: back to the lines"


def test_space_on_a_source_value_toggles_its_pick_and_keeps_the_dropdown_open():
    screen, source, census, journalist = _open()
    with journalist:
        _sized(screen, source, journalist)
        _send(journalist, census, _counts(_listed(_SYSTEMD_UNIT=("cron.service", "sshd.service"))))
        _send(journalist, screen, CLICK(_at(journalist, "bar/source")))
        keyboard = screen.keyboard
        source_dropdown = _at(journalist, "bar/source")
        assert keyboard.focused is source_dropdown, "a mouse open focuses the dropdown too"
        keyboard.focus(next(o for o in _content(source_dropdown)[1].nested if o.tag.attr("value") == "cron.service"))
        _send(journalist, screen, _key(screen, journalist, " "))
        assert ("_SYSTEMD_UNIT", "cron.service") in source.posted[-1].query.picks
        assert _at(journalist, "bar/source").tag.attr("open") == "1" and keyboard.focused.tag.attr("value") == "cron.service"


def test_the_current_priority_again_is_it_alone_then_clicks_add_and_take_out_levels():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = _sized(screen, source, journalist)
        _send(journalist, screen, CLICK(_at(journalist, "bar/prio")))
        options = lambda: _at(journalist, "bar/prio/PRIORITY").nested
        for value, view, summary, on in (
            ("6", "prio=info", "info and above", "0123456"),
            ("6", "level=info", "info only", "6"),
            ("6", "prio=info", "info and above", "0123456"),
            ("5", "prio=notice", "notice and above", "012345"),
            ("5", "level=notice", "notice only", "5"),
            ("3", "level=err&level=notice", "err, notice only", "35"),
            ("5", "level=err", "err only", "3"),
            ("3", "prio=err", "err and above", "0123"),
            ("7", "", "all", "01234567"),
            ("7", "level=debug", "debug only", "7"),
        ):
            _send(journalist, screen, CLICK(next(o for o in options() if o.tag.attr("value") == value)))
            assert journalist.tag.attr("view") == view
            assert _at(journalist, "bar/prio").tag.attr("summary") == summary
            assert "".join(o.tag.attr("value") for o in options() if o.tag.attr("on") == "1") == on, view
            if ninja.tag.attr("fetching") == "1":
                _send(ninja, source, Window((), at_head=True, at_end=True))


def test_a_tab_switch_under_a_focused_value_hands_the_focus_back_to_the_dropdown():
    screen, source, census, journalist = _open()
    with journalist:
        _sized(screen, source, journalist)
        _send(journalist, census, _counts(_listed(_SYSTEMD_UNIT=("cron.service",))))
        _send(journalist, screen, CLICK(_at(journalist, "bar/source")))
        source_dropdown = _at(journalist, "bar/source")
        screen.keyboard.focus(_content(source_dropdown)[1].nested[0])
        _send(journalist, screen, CLICK(_content(source_dropdown)[0].nested[1]))
        assert screen.keyboard.focused is source_dropdown, "KeyNav re-enters it, at the filter"


def test_in_the_time_dropdown_enter_applies_and_escape_clears():
    screen, source, census, journalist = _open()
    with journalist:
        _sized(screen, source, journalist)
        picker = _dropdown_open(journalist, screen, "time").nested[0]
        ninja = journalist.on_focus()
        day = next(d for d in _at(picker, "months/m0").nested if d.tag.attr("pickable") == "1")
        _send(journalist, screen, CLICK(day))
        _send(journalist, screen, _key(screen, journalist, "Enter"))
        assert source.posted[-1].query.since_us > 0 and _at(journalist, "bar/time").tag.attr("open") == "0"
        _send(ninja, source, Window((), at_head=True, at_end=True))
        _dropdown_open(journalist, screen, "time")
        _send(journalist, screen, _key(screen, journalist, "Escape"))
        assert (source.posted[-1].query.since_us, _at(journalist, "bar/time").tag.attr("open")) == (0, "0")


def _edges(caplog) -> set[str]:
    """Every transition logged, as `Source → Target`; a machine's start is none."""
    walk = re.findall(r"\[(\w+) <- (\w+)\]", caplog.text)
    return {f"{old} → {new}" for new, old in walk if old != "start"}


def test_one_position_request_in_flight_then_the_newest_top_every_edge_walked(caplog):
    census, thread = _Posts(), TestEngine()
    positions = PositionRequests(thread, None, census, START)
    caplog.set_level(logging.DEBUG, logger="gannet.hsm.transitions")
    thread.start_machine(positions)
    positions.dispatch(None, NewTop(5))
    positions.dispatch(None, NewTop(5))
    assert [w.ts_us for w in census.posted] == [5], "one Where for one top"
    positions.dispatch(None, NewTop(9))
    positions.dispatch(None, Position(1, 2))
    assert [w.ts_us for w in census.posted] == [5, 9], "the newer top, once the first ended"
    positions.dispatch(None, Position(1, 2))
    positions.dispatch(None, NewCounts())
    positions.dispatch(None, NewTop(9))
    positions.dispatch(None, Position(1, 2))
    positions.dispatch(None, NewScope(replace(START, priorities=range(4))))
    positions.dispatch(None, Position(1, 2))
    assert [w.ts_us for w in census.posted] == [5, 9, 9, 9]
    positions.dispatch(None, NewTop(12))
    positions.dispatch(None, NewTop(13))
    positions.dispatch(None, NewTop(12))
    positions.dispatch(None, Position(1, 2))
    assert [w.ts_us for w in census.posted][-1] == 12, "back on the top in flight: nothing more sent"
    assert _edges(caplog) == {
        "PositionIdle → PositionRequesting",
        "PositionRequesting → PositionStale",
        "PositionStale → PositionRequesting",
        "PositionRequesting → PositionIdle",
        "PositionStale → PositionIdle",
    }


def test_one_histogram_request_in_flight_then_the_newest_scope_every_edge_walked(caplog):
    census, thread = _Posts(), TestEngine()
    histogram = HistogramRequests(thread, VDOM(b'<j>'), census, START)
    caplog.set_level(logging.DEBUG, logger="gannet.hsm.transitions")
    thread.start_machine(histogram)
    histogram.dispatch(None, NewCounts())
    histogram.dispatch(None, NewCounts())
    histogram.dispatch(None, NewScope(replace(START, priorities=range(4))))
    assert len(census.posted) == 1
    histogram.dispatch(None, Buckets(0, 60, ((1, 2, 3),)))
    assert [h.priorities for h in census.posted] == [range(8), range(4)], "the newest scope, once the first ended"
    histogram.dispatch(None, Buckets(0, 60, ((1, 2, 4),)))
    assert histogram.on_tape.counts == ((1, 2, 4),)
    assert _edges(caplog) == {
        "HistogramIdle → HistogramRequesting",
        "HistogramRequesting → HistogramStale",
        "HistogramStale → HistogramRequesting",
        "HistogramRequesting → HistogramIdle",
    }


def test_a_detail_shows_only_its_own_lines_entry_and_closes_every_edge_walked(caplog):
    source, thread = _Posts(), TestEngine()
    detail = Detail(thread, None, source)
    caplog.set_level(logging.DEBUG, logger="gannet.hsm.transitions")
    thread.start_machine(detail)
    lines = VDOM(b'<lines>')
    first, second = VDOM(b'<row>', parent=lines), VDOM(b'<row>', parent=lines)
    detail.dispatch(None, OpenEntry(first, "c1"))
    detail.dispatch(None, OpenEntry(second, "c2"))
    detail.dispatch(None, Entry("c1", fields=(EntryField("A", "1", True),), catalog=""))
    assert not second.nested and detail.state is DetailLoading, "the first line's entry, come late"
    detail.dispatch(None, Entry("c2", fields=(EntryField("B", "2", True),), catalog=""))
    assert second.nested == [detail.node]
    detail.dispatch(None, OpenEntry(first, "c1"))
    assert not second.nested, "another line: the shown one leaves"
    detail.dispatch(None, CloseEntry())
    detail.dispatch(None, CloseEntry())
    assert detail.state is NoDetail and [e.cursor for e in source.posted] == ["c1", "c2", "c1"]
    detail.dispatch(None, OpenEntry(first, "c1"))
    detail.dispatch(None, Entry("c1", fields=(), catalog=""))
    detail.dispatch(None, CloseEntry())
    assert _edges(caplog) == {
        "NoDetail → DetailLoading",
        "DetailLoading → DetailLoading",
        "DetailLoading → DetailOnScreen",
        "DetailOnScreen → DetailLoading",
        "DetailLoading → NoDetail",
        "DetailOnScreen → NoDetail",
    }


def test_an_exclusion_on_an_apps_own_field_shows_in_the_excluded_dropdown_by_its_name():
    _Posts.created = []
    screen = Screen(b'<screen id="t">')
    source, census, thread = _Posts(), _Posts(), _PageThread()
    Keyboard(screen, thread)
    screen.zone = "UTC"
    query, _ = from_query_string("exclude=PROJECT_DIR%3A%2Fhome%2Fx", no_channel)
    journalist = Journalist(screen, source, census, thread, query, "", *CHANNEL_ARGS, parent_vdom=screen.vdom)
    screen.wired_components[journalist.local_id] = journalist
    with journalist:
        _sized(screen, source, journalist)
        excluded = _dropdown_open(journalist, screen, "excluded")
        assert [o.tag.attr("title") for o in _content(excluded)[0].nested] == ["PROJECT_DIR: /home/x"]
        assert _content(excluded)[0].nested[0].tag.attr("count") is None, "the census does not tally it"


def _open_channels(query=START, dashboard="log", add_channel=no_edit, change_channel=no_edit, note_counts={},
                   move_channel=no_edit, read_notes=no_edit, store_choice=no_edit, send_back=no_edit, read_template=no_edit, read_prefixes=no_edit, save_workflow=no_edit, reset_template=no_edit,
                   archive_channel=no_edit, restore_channel=no_edit, delete_channel=no_edit):
    """_open, its channels.db3 holding CHANNELS; visits: each channel marked as opened, in order."""
    _Posts.created = []
    screen = Screen(b'<screen id="t">')
    source, census, thread = _Posts(), _Posts(), _PageThread()
    Keyboard(screen, thread)
    screen.zone = "UTC"
    channels, visits = {channel.id: channel for channel in CHANNELS}, []
    read_channel = lambda number: channels.get(number) or compose_built_in_channel(number, CHANNELS)  # noqa: E731
    journalist = Journalist(screen, source, census, thread, query, "", dashboard, LEVELS, read_channel, visits.append,
                            add_channel, change_channel, move_channel, archive_channel, restore_channel, delete_channel, lambda number: note_counts.get(number, 0), read_notes, store_choice, send_back,
                            read_template, read_prefixes, save_workflow, reset_template, parent_vdom=screen.vdom)
    screen.wired_components[journalist.local_id] = journalist
    return screen, source, census, journalist, visits


def _channel(number: int, title: str, level: str, rule: str, mark_sorted: bool = False) -> Channel:
    return replace(DEFAULT_CHANNEL, id=number, title=title, level=level, this_boot=False, mark_sorted=mark_sorted,
                   rules=(rule_from_query_string(rule),))


CHANNELS = (_channel(3, "disk", "top-priority", "prio=err"), _channel(4, "syncd", "noise", "q=syncd"))


def _channel_counts(**totals: int) -> Counts:
    counts = {int(name.strip("n")): ChannelCount(total, 2, 1_000_000, total, (total,)) for name, total in totals.items()}
    if 3 in counts:
        counts[3] = replace(counts[3], status="err", hour_levels=("err",))
    channel_tally = {("now", 6, "", ""): 7, ("now", 6, "SYSLOG_IDENTIFIER", "syncd"): 7}
    counts |= {ALL_LINES: ChannelCount(90, 0, 1_000_000, 9, (9,)), DEFAULT_LINES: ChannelCount(80, 0, 1_000_000, 8, (8,))}
    return replace(_counts(channel_tally), channels=counts, channel_list=CHANNELS,
                   scopes={DEFAULT_LINES: _scope({("now", 4, "", ""): 80}), 4: ((3, channel_tally),)})


def _grid_rows(journalist) -> dict[str, VDOM]:
    return {row.tag.attr("title"): row for row in _at(journalist, "channels/tree").nested}


def test_f1_lists_the_channels_by_level_and_a_pick_opens_that_channels_own_view():
    screen, source, census, journalist, visits = _open_channels()
    with journalist:
        ninja = _sized(screen, source, journalist)
        _send(journalist, census, _channel_counts(n3=5, n4=10))  # syncd's lines leave Default: read anew
        _send(ninja, source, Window((), at_head=True, at_end=True))
        _send(journalist, screen, Pick("filter", "SYSLOG_IDENTIFIER", "sshd"))
        _send(ninja, source, Window((), at_head=True, at_end=True))
        screen.keyboard.focus(ninja)
        _fkey(screen, "F2")
        dropdown = _at(journalist, "bar/channel")
        opts = _at(dropdown, "CHANNEL").nested
        assert [(o.tag.attr("title"), o.tag.attr("count"), o.tag.attr("status"), o.tag.attr("on")) for o in opts] == [
            ("All", "90", "", "0"), ("Default", "80", "", "1"), ("Unsorted", "", "", "0"),
            ("3 | disk", "5", "err", "0"), ("4 | syncd", "10", "", "0")]
        _send(journalist, screen, CLICK(opts[3]))
        query = source.posted[-1].query
        assert query.channel == CHANNELS[0] and query.picks == frozenset(), "its own view, the picks left behind"
        assert journalist.tag.attr("view") == "channel=3" and dropdown.tag.attr("summary") == "3 | disk"
        assert dropdown.tag.attr("status") == "err", "F2 has the open channel's status"
        assert dropdown.tag.attr("open") == "0" and visits == [3]
        _send(ninja, source, Window((), at_head=True, at_end=True))
        _fkey(screen, "F2")
        _send(journalist, screen, CLICK(_at(dropdown, "CHANNEL").nested[0]))
        assert source.posted[-1].query.channel.rules == source.posted[-1].query.channel.exclude_rules == ()
        assert journalist.tag.attr("view") == "channel=all" and visits == [3, 3], "left: seen up to now"


def test_default_hides_a_new_noise_channels_lines_at_once_and_all_never():
    for name, rules in (("default", CHANNELS[1].rules), ("all", ()), ("unsorted", ())):  # it has no mark_sorted
        query, _ = from_query_string(f"channel={name}", lambda number: compose_built_in_channel(number, ()))
        screen, source, census, journalist, _ = _open_channels(query)
        with journalist:
            _sized(screen, source, journalist)
            _send(journalist, census, _channel_counts(n3=5, n4=10))
            assert source.posted[-1].query.channel.exclude_rules == rules, name


def test_f1_goes_from_the_log_to_the_grid_and_back_and_its_rows_open_channels():
    screen, source, census, journalist, visits = _open_channels()
    with journalist:
        ninja = _sized(screen, source, journalist)
        _send(journalist, census, _channel_counts(n3=5, n4=10))
        screen.keyboard.focus(ninja)
        _fkey(screen, "F1")
        assert journalist.tag.attr("dashboard") == "channels" and journalist.tag.attr("view") == "open=channels"
        rows = _grid_rows(journalist)
        assert list(rows) == ["All", "Default", "Unsorted", "Top priority", "disk", "Noise", "syncd", "Archive"]
        assert [rows[title].tag.attr("badge") for title in ("Default", "disk", "syncd")] == ["0", "#3", "#4"], "the number after the title"
        assert screen.keyboard.focused is rows["Default"], "the open channel's row"
        disk = rows["disk"].nested[0].tag
        assert [disk.attr(name) for name in ("new", "day", "total", "last", "mark_sorted", "rules")] == [
            "2", "5", "5", "1970-01-01 00:00:01", "no", "prio=err"]
        _send(journalist, census, _channel_counts(n3=6, n4=10))
        assert disk.attr("total") == "6", "live"

        _fkey(screen, "F1")
        _fkey(screen, "F1")
        assert journalist.tag.attr("dashboard") == "log" and screen.keyboard.focused is ninja
        _send(journalist, census, _channel_counts(n3=7, n4=10))
        assert disk.attr("total") == "6", "hidden: not written"
        _fkey(screen, "F1")
        assert disk.attr("total") == "7"
        _send(journalist, screen, _key(screen, journalist, "Escape"))
        _send(journalist, screen, _key(screen, journalist, "Escape"))
        assert screen.keyboard.focused is _grid_rows(journalist)["Default"], "Escape: back to what is on screen"
        screen.keyboard.focus(_grid_rows(journalist)["syncd"])
        _send(journalist, screen, _key(screen, journalist, "Enter"))
        assert journalist.tag.attr("dashboard") == "log" and journalist.tag.attr("view") == "channel=4" and visits == [4]
        assert screen.keyboard.focused is ninja

        _fkey(screen, "F1")
        grid = _at(journalist, "channels")
        grid.safe_send(screen, CLICK(_grid_rows(journalist)["disk"]))
        _rounds()
        assert journalist.tag.attr("view") == "channel=3" and visits == [4, 4, 3]


def test_a_channel_dropped_on_another_level_moves_there_and_a_built_in_one_is_not_carried():
    moves = []
    screen, source, census, journalist, _ = _open_channels(dashboard="channels", move_channel=lambda *move: moves.append(move))
    with journalist:
        _send(journalist, census, _channel_counts(n3=5, n4=10))
        rows, grid = _grid_rows(journalist), _at(journalist, "channels")
        assert {title: (row.tag.attr("drag"), row.tag.attr("drop")) for title, row in rows.items()} == {
            "All": (None, None),
            "Default": (None, None),
            "Unsorted": (None, None),
            "Top priority": (None, "channel"),
            "disk": ("channel", None),
            "Noise": (None, "channel"),
            "syncd": ("channel", None),
            "Archive": (None, None),
        }
        grid.safe_send(screen, DROP(target=[rows["syncd"]], onto=[rows["Noise"]]))
        _rounds()
        assert moves == [], "its own level"
        grid.safe_send(screen, DROP(target=[rows["syncd"]], onto=[rows["Top priority"]]))
        _rounds()
        assert moves == [(4, "top-priority")]


def test_a_square_dropped_on_another_level_moves_there_and_a_built_in_one_is_not_carried():
    moves = []
    screen, source, census, journalist, _ = _open_channels(dashboard="squares", move_channel=lambda *move: moves.append(move))
    with journalist:
        _send(journalist, census, _channel_counts(n3=5, n4=10))
        everything, default, unsorted, top, noise, _ = _at(journalist, "squares").nested
        assert [node.tag.attr("drag") for node in (everything, default, unsorted, top, noise)] == [None] * 5
        assert (top.tag.attr("drop"), noise.tag.attr("drop")) == ("channel", "channel")
        [syncd] = noise.nested
        assert syncd.tag.attr("drag") == "channel"
        _send(journalist, screen, DROP(target=[syncd], onto=[noise]))
        assert moves == [], "its own level"
        _send(journalist, screen, CLICK(top))
        _send(journalist, screen, DROP(target=[syncd], onto=[top]))
        assert moves == [(4, "top-priority")], "a folded one takes it too"


def test_the_focus_stays_on_a_square_moved_to_another_level_and_goes_to_the_heading_of_a_folded_one():
    screen, source, census, journalist, _ = _open_channels(dashboard="squares")
    with journalist:
        counts = _channel_counts(n3=5, n4=10)
        _send(journalist, census, counts)
        moved = replace(counts, channel_list=(CHANNELS[0], replace(CHANNELS[1], level="top-priority")))
        top, noise = _at(journalist, "squares").nested[3:5]
        [syncd] = noise.nested
        screen.keyboard.focus(syncd)
        _send(journalist, census, moved)
        assert syncd.parent_vdom is top and screen.keyboard.focused is syncd
        assert screen.keyboard.node.tag.attr("focus") == path_of(syncd) and top in screen.keyboard.focus_path

        _send(journalist, screen, CLICK(noise))
        _send(journalist, census, counts)
        assert syncd.parent_vdom is noise and screen.keyboard.focused is noise


def test_the_focus_goes_with_a_channel_moved_and_to_the_open_ones_row_when_its_new_level_is_closed():
    screen, source, census, journalist, _ = _open_channels(dashboard="channels")
    with journalist:
        counts = _channel_counts(n3=5, n4=10)
        _send(journalist, census, counts)
        moved = replace(counts, channel_list=(CHANNELS[0], replace(CHANNELS[1], level="top-priority")))
        screen.keyboard.focus(_grid_rows(journalist)["syncd"])
        _send(journalist, census, moved)
        assert screen.keyboard.focused is _grid_rows(journalist)["syncd"]

        _send(journalist, census, counts)
        grid = _at(journalist, "channels")
        grid.safe_send(screen, CLICK(_grid_rows(journalist)["Top priority"]))
        screen.keyboard.focus(_grid_rows(journalist)["syncd"])
        _send(journalist, census, moved)
        assert "syncd" not in _grid_rows(journalist)
        assert screen.keyboard.focused is _grid_rows(journalist)["Default"]
        _send(journalist, census, moved)


def test_the_url_opens_the_grid():
    screen, source, census, journalist, _ = _open_channels(dashboard="channels")
    with journalist:
        assert journalist.tag.attr("dashboard") == "channels" and _at(journalist, "bar/md").tag.attr("href") == "view.md?open=channels"
        _send(journalist, census, _channel_counts(n3=5, n4=10))
        assert "disk" in _grid_rows(journalist)


def test_the_grid_has_a_row_per_level_before_any_channel_and_its_first_channel_opens_it():
    screen, source, census, journalist, visits = _open_channels(dashboard="channels")
    with journalist:
        _send(journalist, census, replace(_channel_counts(), channel_list=()))
        rows = _grid_rows(journalist)
        assert list(rows) == ["All", "Default", "Unsorted", "Top priority", "Noise", "Archive"]
        assert rows["Noise"].tag.attr("children") == "0"
        _at(journalist, "channels").safe_send(screen, CLICK(rows["Noise"]))
        _rounds()
        assert journalist.tag.attr("dashboard") == "channels" and visits == [], "nothing below it to open"

        _send(journalist, census, replace(_channel_counts(n4=10), channel_list=CHANNELS[1:]))
        assert list(_grid_rows(journalist)) == ["All", "Default", "Unsorted", "Top priority", "Noise", "syncd", "Archive"]
        _send(journalist, census, _channel_counts(n3=5, n4=10))
        assert list(_grid_rows(journalist)) == ["All", "Default", "Unsorted", "Top priority", "disk", "Noise", "syncd", "Archive"]


def _square_titles(node: VDOM) -> list[str]:
    return [child.tag.attr("title") for child in node.nested]


def test_the_squares_stand_under_their_levels_and_follow_the_counts():
    screen, source, census, journalist, visits = _open_channels(dashboard="squares")
    with journalist:
        assert journalist.tag.attr("view") == "open=squares"
        assert _at(journalist, "bar/md").tag.attr("href") == "view.md?open=channels"
        squares = _at(journalist, "squares")
        assert _square_titles(squares) == ["All", "Default", "Unsorted", "Top priority", "Noise", "Archive"]
        everything, default, _, top, noise, _ = squares.nested
        assert everything.tag.attr("total") == "" and top.tag.attr("count") == "0"

        _send(journalist, census, _channel_counts(n3=5, n4=10))
        assert _square_titles(top) == ["3 | disk"] and _square_titles(noise) == ["4 | syncd"]
        disk = top.nested[0]
        assert [disk.tag.attr(name) for name in ("new", "day", "total", "hours", "hour_levels", "status", "current")] == ["2", "5", "5", "5", "err", "err", "0"]
        assert everything.tag.attr("new") is None and everything.tag.attr("total") == "90"
        assert default.tag.attr("current") == "1" and top.tag.attr("count") == "1"

        stored = replace(_channel_counts(), channels={3: StoreCount(7, 0)})
        _send(journalist, census, stored)
        assert [disk.tag.attr(name) for name in ("new", "day", "total", "hours")] == ["", "", "7", ""], "not counted yet"


def _notes_press(journalist, dashboard: str) -> CLICK | PICK:
    """disk's, in the grid checked to be the only one."""
    if dashboard == "squares":
        return PICK([_square_action(journalist, 3)], [_at(journalist, "channel_menu/notes")])
    [icon] = [node for row in _grid_rows(journalist).values() for node in row.nested[1:]]
    assert (icon.vdom_name, icon.tag.attr("name"), icon.tag.attr("title")) == (b"action", "notes", "notes: 2")
    return CLICK(icon)


def _square_action(journalist, channel_id: int) -> VDOM:
    squares = [square for section in _at(journalist, "squares").nested[3:] for square in section.nested]
    [action] = next(square for square in squares if square.channel_id == channel_id).nested
    return action


@pytest.mark.parametrize("dashboard", ["channels", "squares"])
def test_a_channels_icon_opens_its_notes_read_then_and_the_backdrop_x_or_escape_closes_them(dashboard):
    reads = []

    def read_notes(channel_id: int) -> list[ChannelNote]:
        reads.append(channel_id)
        return [
            ChannelNote(8, 2_000_000, "Fix <it>", "one\n\ttwo", "oleg", "stem", "opus", "s-1", "10.0.0.1"),
            ChannelNote(7, 1_000_000, "Old", "x", "", "", "", "", ""),
        ]

    screen, source, census, journalist, visits = _open_channels(dashboard=dashboard, read_notes=read_notes)
    with journalist:
        counts = replace(_channel_counts(n3=5, n4=10), note_counts={3: 2})
        _send(journalist, census, counts)
        receiver = _at(journalist, "channels") if dashboard == "channels" else journalist
        children = lambda name: [node for node in journalist.nested if node.vdom_name == name]  # noqa: E731
        assert reads == [], "read at the press alone"

        closers = {
            "backdrop": lambda: CLICK(children(b"backdrop")[0]),
            "x": lambda: CLICK(children(b"notes")[0].close),
            "escape": lambda: _key(screen, journalist, "Escape"),
        }
        for number, closer in enumerate(closers.values(), 1):
            receiver.safe_send(screen, _notes_press(journalist, dashboard))
            _rounds()
            [window] = children(b"notes")
            assert reads == [3] * number and window.tag.attr("title") == "3 | disk" and len(children(b"backdrop")) == 1
            assert [(note.tag.attr("title"), note.tag.attr("ts"), note.nested[0].text) for note in window.nested[2:]] == [
                ("Fix <it>", "2000000", b"one\n\ttwo"), ("Old", "1000000", b"x")]
            assert [[note.tag.attr(name) for name in ("user", "host", "ip", "model", "session")] for note in window.nested[2:]] == [
                ["oleg", "stem", "10.0.0.1", "opus", "s-1"], [""] * 5]
            _send(journalist, census, counts)
            assert children(b"notes") == [window], "open while the counts come"
            _send(journalist, screen, closer())
            assert children(b"notes") == children(b"backdrop") == []
        assert journalist.tag.attr("dashboard") == dashboard and visits == [], "the channel itself is not opened"

        receiver.safe_send(screen, _notes_press(journalist, dashboard))
        _rounds()
        _fkey(screen, "F1")
        assert children(b"notes") == [], "F1 leaves them"
        _fkey(screen, "F1")
        _fkey(screen, "F1")
        _send(journalist, census, replace(counts, note_counts={}))
        if dashboard == "channels":
            with pytest.raises(ValueError):
                _notes_press(journalist, dashboard)
        else:
            assert _square_action(journalist, 3).tag.attr("class") == "dots", "with no notes the menu stays, its colour goes"


def _waiting_page(dashboard: str, **decisions):
    """disk has a plain note and two that wait, the older one 7."""
    choices = (NoteChoice(7, 1_000_000, 1, "Stop <it>"), NoteChoice(7, 1_000_000, 2, "Start it"))
    notes = [
        ChannelNote(9, 3_000_000, "Later fix", "z", "oleg", "stem", "opus", "s-1", "", "waiting", 3_000_000, (NoteChoice(9, 1_000_000, 1, "Go", 5),)),
        ChannelNote(8, 2_000_000, "Plain", "y", "oleg", "stem", "opus", "s-1", ""),
        ChannelNote(7, 1_000_000, "Fix", "why", "oleg", "stem", "opus", "s-1", "", "waiting", 1_500_000, choices),
    ]
    page = _open_channels(dashboard=dashboard, read_notes=lambda channel_id: notes, **decisions)
    return page, replace(_channel_counts(n3=5, n4=10), note_counts={3: 3}, waiting_counts={3: 2})


def _hand(journalist, dashboard: str) -> VDOM:
    if dashboard == "squares":
        squares = [square for section in _at(journalist, "squares").nested[3:] for square in section.nested]
        hand, menu = next(square for square in squares if square.channel_id == 3).nested
        assert menu.tag.attr("name") == "menu", "after the hand"
        return hand
    [hand] = [node for row in _grid_rows(journalist).values() for node in row.nested[1:]]
    return hand


@pytest.mark.parametrize("dashboard", ["channels", "squares"])
def test_a_hand_stands_for_the_notes_while_one_waits_and_a_choice_closes_the_window(dashboard):
    decisions = []
    (screen, source, census, journalist, _), counts = _waiting_page(dashboard, store_choice=lambda *decision: decisions.append(decision))
    with journalist:
        _send(journalist, census, counts)
        hand = _hand(journalist, dashboard)
        assert [hand.tag.attr(name) for name in ("name", "class", "title")] == ["notes", "approval", "waits for your approval: 2"]

        receiver = _at(journalist, "channels") if dashboard == "channels" else journalist
        receiver.safe_send(screen, CLICK(hand))
        _rounds()
        copy, _, first, form, *others = _at(journalist, "notes").nested
        assert (copy.tag.attr("name"), copy.tag.attr("href")) == ("copy_url", "channel/3/notes")
        assert (first.tag.attr("title"), first.tag.attr("state")) == ("Fix", "waiting"), "the oldest that waits"
        assert [(note.tag.attr("title"), [(opt.tag.attr("title"), opt.tag.attr("on")) for opt in note.nested[1:]]) for note in others] == [
            ("Later fix", [("1. Go", "1")]), ("Plain", [])]
        assert len(first.nested) == 1, "its choices are the form's buttons"
        assert [(node.tag.attr("name"), node.tag.attr("title")) for node in form.nested[2:]] == [
            ("1", "Stop <it>"), ("2", "Start it"), ("send_back", "Send back with the comment")]

        journalist.patch("approval_comment", {"value": "after six"}, "page")
        _send(journalist, screen, CLICK(_at(journalist, "notes/approval/2")))
        assert decisions == [(3, 7, 1_500_000, 2, "after six")]
        assert not [node for node in journalist.nested if node.vdom_name in (b"notes", b"backdrop")]

        _send(journalist, census, replace(counts, waiting_counts={}))
        if dashboard == "channels":
            assert _hand(journalist, dashboard).tag.attr("class") == "notes", "the notes icon is back"
        else:
            assert _square_action(journalist, 3).tag.attr("name") == "menu"


def test_a_decision_refused_leaves_the_window_open_with_the_reason():
    def send_back(*decision) -> None:
        raise ValueError("Write in the comment what has to change")

    (screen, source, census, journalist, _), counts = _waiting_page("squares", send_back=send_back)
    with journalist:
        _send(journalist, census, counts)
        _send(journalist, screen, CLICK(_hand(journalist, "squares")))
        _send(journalist, screen, CLICK(_at(journalist, "notes/approval/send_back")))
        [error] = journalist.errors().nested
        assert error.tag.attr("text") == "Write in the comment what has to change" and _at(journalist, "notes").nested
        _send(journalist, screen, _key(screen, journalist, "Escape"))
        assert not [node for node in journalist.nested if node.vdom_name == b"notes"]
        assert not getattr(journalist.errors(), "nested", []), "gone with the window"


def test_a_level_folds_its_squares_and_a_square_opens_its_channel():
    screen, source, census, journalist, visits = _open_channels(dashboard="squares")
    with journalist:
        _send(journalist, census, _channel_counts(n3=5, n4=10))
        top, noise = _at(journalist, "squares").nested[3:5]
        _send(journalist, screen, CLICK(top))
        assert (top.tag.attr("open"), noise.tag.attr("open")) == ("0", "1")
        screen.keyboard.focus(top)
        _send(journalist, screen, _key(screen, journalist, "Enter"))
        assert top.tag.attr("open") == "1" and journalist.tag.attr("dashboard") == "squares"
        _send(journalist, screen, CLICK(top.nested[0]))
        assert journalist.tag.attr("dashboard") == "log" and journalist.tag.attr("view") == "channel=3" and visits == [3]
        _fkey(screen, "F1")
        _fkey(screen, "F1")
        assert journalist.tag.attr("dashboard") == "squares" and screen.keyboard.focused is top.nested[0]
        assert top.nested[0].tag.attr("current") == "1"


def test_a_channel_that_changed_its_level_and_title_moves_in_both_dashboards():
    for dashboard in ("channels", "squares"):
        screen, source, census, journalist, _ = _open_channels(dashboard=dashboard)
        with journalist:
            counts = _channel_counts(n3=5, n4=10)
            _send(journalist, census, counts)
            moved = replace(CHANNELS[0], title="Disk", level="noise")
            _send(journalist, census, replace(counts, channel_list=(moved, CHANNELS[1])))
            if dashboard == "channels":
                assert list(_grid_rows(journalist)) == ["All", "Default", "Unsorted", "Top priority", "Noise", "Disk", "syncd", "Archive"]
            else:
                top, noise = _at(journalist, "squares").nested[3:5]
                assert _square_titles(top) == [] and _square_titles(noise) == ["3 | Disk", "4 | syncd"]
                assert (top.tag.attr("count"), noise.tag.attr("count"), noise.nested[0].tag.attr("status")) == ("0", "2", "err")
            _send(journalist, census, counts)  # back: the level it emptied fills again
            if dashboard == "channels":
                assert list(_grid_rows(journalist)) == ["All", "Default", "Unsorted", "Top priority", "disk", "Noise", "syncd", "Archive"]
            else:
                assert [(_square_titles(level), level.tag.attr("count")) for level in (top, noise)] == [(["3 | disk"], "1"), (["4 | syncd"], "1")]


def _type_value(journalist, screen, name: str, value: str) -> None:
    assert isinstance(journalist, Patchable), "the session drops an <attr> to any other component"
    [field] = journalist.token_search(f' id="{name}"'.encode())
    _send(journalist, screen, SETATT(field, {"value": value}))


def _button(journalist, name: str) -> VDOM:
    return _at(journalist, f"bar/channel/channel_form/{name}")


def _open_form(journalist, screen) -> VDOM:
    """F2 F2, the channel's button then."""
    _fkey(screen, "F2")
    _fkey(screen, "F2")
    return _at(journalist, "bar/channel")


def _window_actions(journalist) -> list[str]:
    return [node.tag.attr("name") for node in _at(journalist, "bar/channel").nested if node.vdom_name == b"action"]


def _form_buttons(journalist) -> list[str]:
    """Those of the heading line, in its order: a split button's as <button>/<choice>."""
    heading_line = _at(journalist, "bar/channel/channel_form").nested
    title = next(i for i, node in enumerate(heading_line) if node.tag.attr("name") == "title")
    assert not [node for node in heading_line[title:] if "FormSubmit" in (node.tag.attr("class") or "")]
    names = []
    for node in heading_line[:title]:
        if node.vdom_name == b"control":
            names.append(node.tag.attr("name"))
        elif node.vdom_name == b"option_button":
            names += [f"save/{choice.tag.attr('name')}" for choice in node.nested]
    return names


def test_f2_twice_over_a_built_in_channel_makes_one_of_the_filter():
    made = []

    def add_channel(settings, rules, markers):
        made.append((settings, rules, markers))
        return 3

    screen, source, census, journalist, visits = _open_channels(add_channel=add_channel)
    with journalist:
        ninja = _sized(screen, source, journalist)
        _send(journalist, screen, Pick("filter", "SYSLOG_IDENTIFIER", "a&b"))
        _send(ninja, source, Window((), at_head=True, at_end=True))
        _fkey(screen, "F2")
        assert _window_actions(journalist) == ["edit", "notes"] and _at(journalist, "bar/channel/edit").tag.attr("title") == "new channel"
        _fkey(screen, "F2")
        gear = _at(journalist, "bar/channel")
        assert gear.tag.attr("open") == "1" and _form_buttons(journalist) == ["create"]
        [rules] = journalist.token_search(b' id="rules"')
        assert rules.nested[0].text == b"pick=ident:a%26b"

        form = _at(journalist, "bar/channel/channel_form")
        _type_value(journalist, screen, "title", "mine")
        _send(journalist, census, _channel_counts(n3=5, n4=10))
        assert _at(journalist, "bar/channel/channel_form") is form, "the counts leave what is typed"
        _type_value(journalist, screen, "level", "top-priority")
        _type_value(journalist, screen, "rules", "pick=ident:a%26b\n\nq=x y")
        _type_value(journalist, screen, "markers", "err q=broken pipe\n")
        _send(journalist, screen, CLICK(_button(journalist, "create")))
        assert made == [(
            ChannelSettings("mine", "top-priority", "all", "", ""),
            (rule_from_query_string("pick=ident%3Aa%26b"), rule_from_query_string("q=x+y")),
            (Marker("err", rule_from_query_string("q=broken+pipe")),)
        )]
        assert gear.tag.attr("open") == "0" and journalist.tag.attr("view") == "channel=3"


def test_the_edit_window_links_the_channels_notes_with_their_count_as_it_opens():
    note_counts = {3: 2}
    query, _ = from_query_string("channel=3", lambda number: CHANNELS[0])
    screen, source, census, journalist, _ = _open_channels(query, note_counts=note_counts)
    with journalist:
        for count in (2, 5):
            note_counts[3] = count
            gear = _open_form(journalist, screen)
            heading, notes = _at(journalist, "bar/channel/channel_form").nested[:2]
            assert heading.tag.attr("name") == "heading"
            assert (notes.tag.attr("title"), notes.tag.attr("href")) == (f"notes: {count}", "channel/3/notes")
            _fkey(screen, "F2")
            assert gear.tag.attr("open") == "0" and gear.nested == [], "a third F2 closes it"


def test_f2_f3_opens_the_open_channels_notes_over_the_lines_and_escape_leaves_the_search_shut():
    note = ChannelNote(8, 2_000_000, "Fix", "one", "oleg", "stem", "opus", "s-1", "10.0.0.1")
    query, _ = from_query_string("channel=3", lambda number: CHANNELS[0])
    screen, source, census, journalist, _ = _open_channels(query, note_counts={3: 1}, read_notes={3: [note]}.__getitem__)
    with journalist:
        screen.keyboard.focus(_sized(screen, source, journalist))
        names = lambda parent: [node.tag.attr("name") for node in parent.nested]  # noqa: E731
        assert "notes" not in names(_at(journalist, "bar")), "no button in the bar"
        _fkey(screen, "F2")
        assert _at(journalist, "bar/channel/notes").tag.attr("title") == "notes: 1"
        _fkey(screen, "F3")
        window = _at(journalist, "notes")
        assert window.tag.attr("title") == "3 | disk" and window.nested[2].tag.attr("title") == "Fix"
        assert _at(journalist, "bar/channel").tag.attr("open") == "0"
        assert [node for node in journalist.nested if node.vdom_name == b"backdrop"]
        _send(journalist, screen, _key(screen, journalist, "x"))
        assert "searchbar" not in names(journalist) and "notes" in names(journalist), "a key typed is no search"
        _send(journalist, screen, _key(screen, journalist, "Escape"))
        assert "notes" not in names(journalist) and not [node for node in journalist.nested if node.vdom_name == b"backdrop"]
        _fkey(screen, "F3")
        assert "searchbar" in names(journalist), "F3 alone is the search"


def test_f2s_notes_button_is_waiting_while_a_note_of_the_open_channel_waits_live():
    query, _ = from_query_string("channel=3", lambda number: CHANNELS[0])
    screen, source, census, journalist, _ = _open_channels(query)
    with journalist:
        _sized(screen, source, journalist)
        counts = _channel_counts(n3=5, n4=10)
        _send(journalist, census, replace(counts, waiting_counts={4: 1}))
        _fkey(screen, "F2")
        notes = _at(journalist, "bar/channel/notes")
        assert notes.tag.attr("class") == "act", "another channel's"
        for waiting_counts, name in (({3: 1}, "act waiting"), ({}, "act")):
            _send(journalist, census, replace(counts, waiting_counts=waiting_counts))
            assert _at(journalist, "bar/channel/notes") is notes and notes.tag.attr("class") == name


def test_save_as_new_channel_is_under_saves_arrow_and_makes_one_of_the_fields():
    made = []
    query, _ = from_query_string("channel=3", lambda number: CHANNELS[0])
    screen, source, census, journalist, _ = _open_channels(
        query, add_channel=lambda settings, rules, markers: made.append(settings.title) or 4)
    with journalist:
        _open_form(journalist, screen)
        save, create = _button(journalist, "save").nested
        assert (save.tag.attr("menu"), create.tag.attr("title") or create.tag.attr("label")) == ("no", "Save as new channel")
        assert screen.keyboard.focused is not save and _button(journalist, "title").tag.attr("autofocus") == "1"
        _type_value(journalist, screen, "title", "disk two")
        _send(journalist, screen, CLICK(create))
        assert made == ["disk two"] and journalist.tag.attr("view") == "channel=4"


def test_f2_twice_changes_the_open_channel_and_a_refusal_keeps_the_window():
    calls = []

    def change_channel(channel_id, settings, rules, markers):
        calls.append((channel_id, settings, rules, markers))
        if settings.title == "syncd":
            raise ValueError("channel 4 has the title 'syncd' already")

    query, _ = from_query_string("channel=3", lambda number: CHANNELS[0])
    screen, source, census, journalist, visits = _open_channels(query, change_channel=change_channel)
    with journalist:
        _send(journalist, census, _channel_counts(n3=5, n4=10))
        gear = _open_form(journalist, screen)
        assert _form_buttons(journalist)[2:] == ["save/save", "save/create"]
        _type_value(journalist, screen, "title", "syncd")
        _send(journalist, screen, CLICK(_button(journalist, "save/save")))
        [error] = journalist.errors().nested
        assert "has the title" in error.tag.attr("text") and gear.tag.attr("open") == "1"

        _type_value(journalist, screen, "title", "disk")
        _type_value(journalist, screen, "rules", "nonsense")
        _send(journalist, screen, CLICK(_button(journalist, "save/save")))
        assert len(calls) == 1 and "nonsense" in journalist.errors().nested[0].tag.attr("text")

        _type_value(journalist, screen, "rules", "prio=err")
        _type_value(journalist, screen, "markers", "loud q=x")
        _send(journalist, screen, CLICK(_button(journalist, "save/save")))
        assert len(calls) == 1 and "marker level 'loud'" in journalist.errors().nested[0].tag.attr("text")
        _type_value(journalist, screen, "markers", "")
        _send(journalist, screen, _key(screen, _button(journalist, "title"), "x"))
        assert gear.tag.attr("open") == "1", "a key in the window opens no search"
        _send(journalist, screen, CLICK(_button(journalist, "save/save")))
        assert calls[-1] == (3, ChannelSettings("disk", "top-priority", "all", "", ""), CHANNELS[0].rules, ())
        assert gear.tag.attr("open") == "0" and journalist.tag.attr("dashboard") == "log"
        assert not journalist.errors() or not journalist.errors().nested


def test_over_a_dashboard_the_logs_buttons_and_keys_are_gone_and_the_log_has_them_back_in_order():
    screen, source, census, journalist, _ = _open_channels()
    with journalist:
        _sized(screen, source, journalist)
        names = lambda: [item.tag.attr("name") for item in _at(journalist, "bar").nested]
        of_the_log = names()
        assert of_the_log[:3] == ["dashboard", "channel", "find"]
        for _ in ("channels", "squares"):
            _fkey(screen, "F1")
            assert names() == ["dashboard", "settings", "workflow", "help", "md"]
            for key in ("F2", "F3", "F4", "F10"):
                assert screen.keyboard._find_accelerator(key) is None
            _send(journalist, screen, _key(screen, journalist, "x"))
            assert "searchbar" not in [node.tag.attr("name") for node in journalist.nested], "nothing to search"
        _fkey(screen, "F1")
        assert names() == of_the_log
        _fkey(screen, "F2")
        assert _at(journalist, "bar/channel").tag.attr("open") == "1"


def test_f1s_button_names_the_view_and_a_click_goes_to_the_next():
    screen, source, census, journalist, _ = _open_channels()
    with journalist:
        _sized(screen, source, journalist)
        button = _at(journalist, "bar/dashboard")
        summaries = []
        for _ in range(3):
            _send(journalist, screen, CLICK(button))
            summaries.append(button.tag.attr("summary"))
        assert summaries == ["channels", "squares", "log"]
        assert button.tag.attr("accel") == "F1" and button.tag.attr("open") == "0" and button.nested == []


def test_f2_twice_over_excluded_lines_makes_them_noise_and_default_is_shown_without_them():
    made = []

    def add_channel(settings, rules, markers):
        made.append((settings, rules, markers))
        return 4

    screen, source, census, journalist, _ = _open_channels(add_channel=add_channel)
    with journalist:
        ninja = _sized(screen, source, journalist)
        for value in ("syncd", "akonadiserver"):
            _send(journalist, screen, Pick("exclude", "SYSLOG_IDENTIFIER", value))
            _send(ninja, source, Window((), at_head=True, at_end=True))
        _open_form(journalist, screen)
        _send(journalist, screen, CLICK(_button(journalist, "create")))
        assert made == [(
            ChannelSettings("akonadiserver, syncd", "noise", "all", "", "", "yes"),
            (rule_from_query_string("pick=ident:akonadiserver"), rule_from_query_string("pick=ident:syncd")),
            ()
        )]
        query = source.posted[-1].query
        assert (query.channel.id, query.channel.exclude_rules, query.excludes) == (DEFAULT_LINES, CHANNELS[1].rules, frozenset())


def test_excludes_beside_another_filter_are_no_noise():
    query, _ = from_query_string("prio=err&exclude=ident:syncd", lambda number: DEFAULT_CHANNEL)
    values = list_form_values(query, LEVELS)
    assert (values["level"], values["rules"]) == ("top-priority", "prio=err&exclude=ident:syncd")


def test_the_filters_count_the_open_channel_alone_by_its_markers():
    """syncd's lines are logged as info; its markers call them err."""
    query, _ = from_query_string("channel=4", lambda number: CHANNELS[1])
    screen, source, census, journalist, _ = _open_channels(query)
    with journalist:
        _sized(screen, source, journalist)
        counts = _channel_counts(n3=5, n4=7)
        _send(journalist, census, counts)
        assert {ask.channel_id for ask in census.posted if type(ask) in (Where, Histogram)} == {4}
        _fkey(screen, "F4")
        opts = _content(_at(journalist, "bar/prio"))[0].nested
        assert [o.tag.attr("count") for o in opts] == ["0", "0", "0", "7", "0", "0", "0", "0"], "none of Default's 80 warnings"
        assert journalist.bar.source_list.values["SYSLOG_IDENTIFIER"] == [("syncd", "syncd")]

        _send(journalist, census, replace(counts, scopes={}))
        assert [o.tag.attr("count") for o in opts] == [""] * 8, "not counted yet: no number of another channel's"


def test_a_publish_is_added_up_only_for_a_list_that_shows_it(monkeypatch):
    """It walks every unit of the journal: with no list open nobody reads the sums."""
    screen, source, census, journalist, _ = _open_channels()
    with journalist:
        _sized(screen, source, journalist)
        calls = []
        monkeypatch.setattr(journalist_module, "aggregate_counts", lambda *args: calls.append(args) or aggregate_counts(*args))
        _send(journalist, census, _counts({("now", 3, "", ""): 5}))
        assert calls == []
        _fkey(screen, "F4")
        assert len(calls) == 1
        assert _content(_at(journalist, "bar/prio"))[0].nested[3].tag.attr("count") == "5"
        _send(journalist, census, _counts({("now", 3, "", ""): 6}))
        assert _content(_at(journalist, "bar/prio"))[0].nested[3].tag.attr("count") == "6"


def test_f9_over_the_channels_opens_the_workflows_template_and_a_refusal_keeps_what_is_typed():
    stored = [WorkflowTemplate("Default Template", "# Work\n{{ host }}")]

    modes = [WorkflowPrefixes("act", "ask", "proactive")]

    def save_workflow(prefixes, template):
        if "{{ nope }}" in template.body:
            raise ValueError("line 1: 'nope' is undefined")
        modes.append(prefixes)
        stored.append(template)

    screen, source, census, journalist, _ = _open_channels(
        dashboard="channels", read_template=lambda: stored[-1], read_prefixes=lambda: modes[-1], save_workflow=save_workflow,
        reset_template=lambda: stored.append(stored[0]))
    with journalist:
        _send(journalist, census, _channel_counts(n3=5, n4=10))
        assert [n.tag.attr("name") for n in _at(journalist, "bar").nested] == ["dashboard", "settings", "workflow", "help", "md"]
        assert _at(journalist, "bar/workflow").tag.attr("href") == "AgentWorkflow.md"
        _fkey(screen, "F9")
        settings = _at(journalist, "bar/settings")
        assert [(n.tag.attr("title"), n.tag.attr("accel")) for n in settings.nested] == [("edit prompt", "F1"), ("open archived (0)", "F2")]
        _fkey(screen, "F1")
        form = _at(settings, "workflow_form")
        [text] = journalist.token_search(b' id="workflow_text"')
        assert settings.tag.attr("open") == "1" and text.nested[0].text == b"# Work\n{{ host }}"
        assert [n.tag.attr("name") for n in form.nested][-1] == "save_template", "nothing to reset"

        assert [(n.tag.attr("name"), n.tag.attr("on")) for n in form.nested if n.vdom_name == b"toggle"] == [("proactive", "1"), ("asking", "0")]
        _send(journalist, screen, CLICK(form.xpath('toggle[@name="asking"]')))
        assert [n.tag.attr("on") for n in form.nested if n.vdom_name == b"toggle"] == ["0", "1"] and len(modes) == 1, "in use once saved"
        _type_value(journalist, screen, "workflow_asking", "ask more")

        _type_value(journalist, screen, "workflow_title", "Mine")
        _type_value(journalist, screen, "workflow_text", "{{ nope }}")
        _send(journalist, screen, CLICK(_at(form, "save_template")))
        assert "nope" in journalist.errors().nested[0].tag.attr("text") and _at(settings, "workflow_form") is form
        _type_value(journalist, screen, "workflow_text", "Obey\n")
        _send(journalist, screen, CLICK(_at(form, "save_template")))
        assert modes[-1] == WorkflowPrefixes("act", "ask more", "asking")
        assert stored[-1] == WorkflowTemplate("Mine", "Obey\n") and settings.tag.attr("open") == "0"
        assert not journalist.errors() or not journalist.errors().nested

        _fkey(screen, "F9")
        _fkey(screen, "F1")
        _send(journalist, screen, CLICK(_at(settings, "workflow_form/reset_template")))
        assert stored[-1].title == "Default Template" and settings.nested == []
        _fkey(screen, "F1")
        _fkey(screen, "F1")
        _fkey(screen, "F9")
        assert _at(journalist, "bar/fields").tag.attr("open") == "1", "over the log F9 is the fields'"


def _archive_counts(counts: Counts) -> Counts:
    """disk archived."""
    return replace(
        counts,
        channel_list=CHANNELS[1:],
        archived=(replace(CHANNELS[0], archived_us=5),),
        channels={number: count for number, count in counts.channels.items() if number != 3}
    )


def test_the_edit_window_archives_the_open_channel_and_shows_default():
    calls = []
    query, _ = from_query_string("channel=3", lambda number: CHANNELS[0])
    screen, source, census, journalist, _ = _open_channels(query, archive_channel=calls.append)
    with journalist:
        _sized(screen, source, journalist)
        _fkey(screen, "F2")
        assert _window_actions(journalist) == ["edit", "notes"] and _at(journalist, "bar/channel/edit").tag.attr("title") == "edit channel"
        _fkey(screen, "F2")
        assert _form_buttons(journalist) == ["delete", "archive", "save/save", "save/create"]
        _send(journalist, screen, CLICK(_button(journalist, "archive")))
        assert calls == [3] and journalist.tag.attr("view") == "" and _at(journalist, "bar/channel").tag.attr("open") == "0"


def test_the_edit_window_deletes_at_a_second_press_elsewhere_and_leaves_what_is_typed():
    calls = []
    query, _ = from_query_string("channel=3", lambda number: CHANNELS[0])
    screen, source, census, journalist, _ = _open_channels(query, delete_channel=calls.append)
    with journalist:
        _sized(screen, source, journalist)
        press = lambda name: _send(journalist, screen, CLICK(_button(journalist, name)))  # noqa: E731
        _open_form(journalist, screen)
        _type_value(journalist, screen, "title", "disk two")
        press("delete")
        assert _form_buttons(journalist) == ["keep", "delete_now", "save/save", "save/create"] and calls == []
        assert screen.keyboard.focused.tag.attr("name") == "keep"
        press("keep")
        assert _form_buttons(journalist) == ["delete", "archive", "save/save", "save/create"]
        assert journalist.bar.form.values["title"] == "disk two"
        press("delete")
        _send(journalist, screen, _key(screen, journalist, "Escape"))
        _open_form(journalist, screen)
        assert _form_buttons(journalist) == ["delete", "archive", "save/save", "save/create"], "Escape ends the wait"
        press("delete")
        press("delete_now")
        assert calls == [3] and journalist.tag.attr("view") == "" and _at(journalist, "bar/channel").tag.attr("open") == "0"


def test_an_archived_channel_open_in_the_log_is_restored_from_f2_and_not_edited():
    calls = []
    query, _ = from_query_string("channel=3", lambda number: CHANNELS[0])
    screen, source, census, journalist, _ = _open_channels(query, restore_channel=calls.append)
    with journalist:
        _sized(screen, source, journalist)
        _send(journalist, census, _archive_counts(_channel_counts(n3=5, n4=10)))
        _fkey(screen, "F2")
        assert _window_actions(journalist) == ["restore", "notes"]
        _fkey(screen, "F2")
        assert calls == [3] and _at(journalist, "bar/channel").tag.attr("open") == "0"
        assert journalist.tag.attr("view") == "channel=3"


def test_a_squares_menu_archives_restores_and_deletes_and_the_dashboard_stays():
    calls = []
    query, _ = from_query_string("channel=3", lambda number: CHANNELS[0])
    screen, source, census, journalist, _ = _open_channels(
        query,
        "squares",
        archive_channel=lambda number: calls.append(("archive", number)),
        restore_channel=lambda number: calls.append(("restore", number)),
        delete_channel=lambda number: calls.append(("delete", number))
    )
    with journalist:
        counts = _channel_counts(n3=5, n4=10)
        _send(journalist, census, counts)
        squares = _at(journalist, "squares")
        assert [square.nested[0].tag.attr("menu") for square in squares.nested[:3]] == ["built_in_menu"] * 3
        assert [_square_action(journalist, number).tag.attr("menu") for number in (3, 4)] == ["channel_menu"] * 2

        def pick(number: int, name: str) -> None:
            action = _square_action(journalist, number)
            _send(journalist, screen, PICK([action], [_at(journalist, f"{action.tag.attr('menu')}/{name}")]))

        pick(3, "archive")
        assert calls == [("archive", 3)] and journalist.tag.attr("dashboard") == "squares"
        assert squares.nested[1].tag.attr("current") == "1", "the page left it for Default"

        _send(journalist, census, _archive_counts(counts))
        archive = squares.nested[-1]
        assert (archive.tag.attr("title"), archive.tag.attr("open"), archive.tag.attr("drop")) == ("Archive", "0", None)
        [disk] = archive.nested
        assert (disk.tag.attr("archived"), disk.tag.attr("drag"), disk.nested[0].tag.attr("menu")) == ("1", None, "archive_menu")
        pick(3, "restore")
        assert calls[1:] == [("restore", 3)]
        _send(journalist, census, counts)
        assert _square_titles(squares) == ["All", "Default", "Unsorted", "Top priority", "Noise", "Archive"]
        assert squares.nested[3].nested[0].tag.attr("drag") == "channel"

        pick(3, "delete")
        confirm = _square_action(journalist, 3)
        assert confirm.tag.attr("name") == "delete_now" and len(calls) == 2
        _send(journalist, screen, _key(screen, journalist, "Escape"))
        assert _square_action(journalist, 3).tag.attr("name") == "menu"
        pick(3, "delete")
        _send(journalist, screen, CLICK(_square_action(journalist, 3)))
        assert calls[2:] == [("delete", 3)] and journalist.tag.attr("dashboard") == "squares"


@pytest.mark.parametrize("dashboard", ["channels", "squares"])
def test_f9_f2_opens_the_archive_and_puts_the_focus_in_it(dashboard):
    screen, source, census, journalist, _ = _open_channels(dashboard=dashboard)
    with journalist:
        counts = _channel_counts(n3=5, n4=10)
        _send(journalist, census, counts)
        empty = {"channels": "Default", "squares": "Archive"}[dashboard]  # a level's row in the grid is no stop
        for archived_counts, title in ((counts, empty), (_archive_counts(counts), "disk" if dashboard == "channels" else "3 | disk")):
            _send(journalist, census, archived_counts)
            for _ in range(2):  # open already, it stays open
                _fkey(screen, "F9")
                _fkey(screen, "F2")
                assert screen.keyboard.focused.tag.attr("title") == title
                assert _at(journalist, "bar/settings").tag.attr("open") == "0" and journalist.tag.attr("dashboard") == dashboard


def test_the_grids_archive_is_the_last_row_closed_and_a_channel_in_it_is_restored():
    calls = []
    screen, source, census, journalist, _ = _open_channels(dashboard="channels", restore_channel=calls.append)
    with journalist:
        counts = _channel_counts(n3=5, n4=10)
        _send(journalist, census, counts)
        _send(journalist, census, _archive_counts(counts))
        grid = _at(journalist, "channels")
        assert list(_grid_rows(journalist)) == ["All", "Default", "Unsorted", "Top priority", "Noise", "syncd", "Archive"]
        grid.safe_send(screen, CLICK(_grid_rows(journalist)["Archive"]))
        _rounds()
        disk = _grid_rows(journalist)["disk"]
        assert disk.tag.attr("drag") is None
        [restore] = disk.nested[1:]
        grid.safe_send(screen, CLICK(restore))
        _rounds()
        assert calls == [3]
        _send(journalist, census, counts)
        assert list(_grid_rows(journalist)) == ["All", "Default", "Unsorted", "Top priority", "disk", "Noise", "syncd", "Archive"]


def _address(journalist) -> tuple[str, str]:
    return journalist.tag.attr("entry"), journalist.tag.attr("view")


def test_another_channel_or_dashboard_is_a_history_entry_and_a_filter_is_not():
    screen, source, census, journalist, _ = _open_channels()
    with journalist:
        ninja = _sized(screen, source, journalist)
        _send(journalist, census, _channel_counts(n3=5, n4=10))
        assert _address(journalist) == ("0", "")
        _send(journalist, screen, Pick("filter", "SYSLOG_IDENTIFIER", "sshd"))
        assert _address(journalist) == ("0", "pick=ident%3Asshd"), "the shown entry rewritten"
        screen.keyboard.focus(ninja)
        _fkey(screen, "F1")
        assert _address(journalist) == ("1", "open=channels")
        _send(journalist, census, _channel_counts(n3=6, n4=10))
        assert _address(journalist) == ("1", "open=channels"), "a census publish opens nothing"


def test_back_and_forward_show_the_address_and_make_no_entry():
    screen, source, census, journalist, visits = _open_channels()
    with journalist:
        ninja = _sized(screen, source, journalist)
        _send(journalist, census, _channel_counts(n3=5, n4=10))  # syncd's lines leave Default: read anew
        _send(ninja, source, Window((), at_head=True, at_end=True))
        screen.keyboard.focus(ninja)
        _fkey(screen, "F1")
        screen.keyboard.focus(_grid_rows(journalist)["syncd"])
        _send(journalist, screen, _key(screen, journalist, "Enter"))
        _send(ninja, source, Window((), at_head=True, at_end=True))
        assert _address(journalist) == ("2", "channel=4")

        _send(journalist, screen, PageAddress("open=channels"))
        assert _address(journalist) == ("2", "open=channels") and journalist.tag.attr("dashboard") == "channels"
        assert screen.keyboard.focused is _grid_rows(journalist)["syncd"], "on the row it was opened from"

        source.posted.clear()
        _send(journalist, screen, PageAddress("channel=4&top=1970-01-01T00:00:02.000Z"))
        assert _address(journalist) == ("2", "channel=4") and journalist.tag.attr("dashboard") == "log"
        assert isinstance(source.posted[0], Tail), "the same query, read anew"
        _send(ninja, source, Cancelled())
        assert isinstance(source.posted[-1], Seek) and source.posted[-1].position == "p:2000000", "where it was scrolled to"

        _send(ninja, source, Window((Line("c1", {"ts": "2000000"}),), at_head=True, at_end=True, focus="c1"))
        _send(journalist, screen, PageAddress("channel=3"))
        assert source.posted[-1].query.channel == CHANNELS[0] and visits[-2:] == [4, 3], "one left, one opened"
        _fkey(screen, "F1")
        assert _address(journalist) == ("3", "open=channels"), "the next move is an entry again"


def test_back_to_a_deleted_channel_keeps_the_view_and_says_why():
    def read_channel(channel_id: int) -> Channel:
        raise ValueError(f"journal URL: no channel {channel_id}")

    _Posts.created = []
    screen = Screen(b'<screen id="t">')
    source, census, thread = _Posts(), _Posts(), _PageThread()
    Keyboard(screen, thread)
    args = [read_channel if arg is no_channel else arg for arg in CHANNEL_ARGS]
    with Journalist(screen, source, census, thread, START, "", *args, parent_vdom=screen.vdom) as journalist:
        _sized(screen, source, journalist)
        _send(journalist, screen, PageAddress("channel=9"))
        [error] = journalist.errors().nested
        assert error.tag.attr("text") == "journal URL: no channel 9" and _address(journalist) == ("0", "")
        _send(journalist, screen, _key(screen, journalist, "Escape"))
        _fkey(screen, "F1")
        assert not journalist.errors().nested, "gone with the view it was over"


def test_escape_in_the_log_goes_back_once_nothing_is_open():
    screen, source, census, journalist = _open()
    with journalist:
        ninja = _sized(screen, source, journalist)
        steps = []
        for opens in (lambda: _dropdown_open(journalist, screen, "prio"), lambda: _send(journalist, screen, Search("x")), lambda: None):
            opens()
            _send(ninja, source, Window((), at_head=True, at_end=True)) if ninja.tag.attr("fetching") == "1" else None
            _send(journalist, screen, _key(screen, journalist, "Escape"))
            steps.append(journalist.tag.attr("go_back"))
        assert steps == ["0", "0", "1"], "a dropdown, a search, then the log itself"
        _send(journalist, screen, PageAddress("open=channels"))
        _send(journalist, screen, _key(screen, journalist, "Escape"))
        assert journalist.tag.attr("go_back") == "1", "a dashboard stays"
