# SPDX-License-Identifier: AGPL-3.0-only
"""/view.md: the refresh param split from the page's, the view's lines read and rendered as Markdown."""

from __future__ import annotations

from urllib.parse import parse_qs

import pytest

from gannet.vdom.server.scroll_ninja import Line, Window
from journalist.ram_index import Budget, RamIndex
from journalist.source import DEFAULT_CHANNEL, DEFAULT_LINES
from journalist.view_md import VIEW_COLUMNS, list_param_notes, list_params_compact, read_view_window, render_markdown, split_columns, split_fields, split_help, split_refresh
from journalist.view_url import from_params, from_query_string, parse_time


def no_channel(channel_id: int):
    assert channel_id == DEFAULT_LINES, f"channel {channel_id} read"
    return DEFAULT_CHANNEL

TS = parse_time("2026-12-02T16:51:48.123Z")


def _line(cursor: str, msg: str, **attrs: str) -> Line:
    return Line(cursor, {"ts": str(TS), "prio": "3", "host": "iris", "ident": "sshd", "pid": "42", "unit": "sshd.service", "msg": msg, **attrs})


def _params(text: str) -> dict[str, list[str]]:
    return parse_qs(text, keep_blank_values=True)


def test_refresh_is_split_off_and_the_rest_is_the_pages_query():
    params, refresh = split_refresh(_params("prio=err&refresh=5&q=fail"))
    assert refresh == 5
    assert from_params(params, no_channel)[0] == from_query_string("prio=err&q=fail", no_channel)[0]
    assert split_refresh(_params("prio=err")) == ({"prio": ["err"]}, 0)


@pytest.mark.parametrize("bad", ["refresh=0", "refresh=x", "refresh=", "refresh=1&refresh=2"])
def test_a_bad_refresh_raises(bad):
    with pytest.raises(ValueError, match="refresh"):
        split_refresh(_params(bad))


URL = "http://journal.example/view.md"
READ = parse_time("2026-12-09T09:00:00Z")


def _render(text: str, window: Window, notes: bool = True, fields: tuple[str, ...] = (),
            columns: tuple[str, ...] = (), many_machines: bool = False) -> str:
    params = {
        name: tuple(values)
        for name, values in _params(text).items()
    }
    listing = list_param_notes(params) if notes else list_params_compact(params)
    return render_markdown(URL, "demo", READ, params, listing, window, fields, columns, many_machines)


def test_the_heading_names_host_params_and_time_then_the_url_and_lines_unfenced():
    text = _render("prio=err&pick=ident:sshd", Window((_line("c1", "Failed password"),), at_head=False, at_end=True))
    assert text.startswith(
        "# Journal of demo: prio=err&pick=ident:sshd, read 2026-12-09T09:00:00.000Z\n\n"
        "http://journal.example/view.md?prio=err&pick=ident:sshd\n"
    )
    assert "Lines: 1, 2026-12-02T16:51:48.123Z to 2026-12-02T16:51:48.123Z; earlier lines not shown\n" in text
    assert text.endswith("\n\n2026-12-02T16:51:48.123Z err     sshd[42]: Failed password\n")
    assert "```" not in text and "journal.html" not in text


def test_every_param_is_listed_an_absent_one_bare_a_repeated_one_per_value():
    text = _render("pick=ident:a&pick=ident:b", Window((), at_head=True, at_end=True))
    names = [
        row.split("=")[0]
        for row in text.split("Params, an empty one not applied:\n\n")[1].split("\n\n")[0].splitlines()
    ]
    assert names == ["channel", "prio", "level", "boot", "pick", "pick", "exclude", "since", "until", "q", "re", "match", "at", "cursor", "top", "refresh", "fields", "cols", "open", "help"]
    assert "\nprio=   " in text and "\npick=ident:a " in text and "\npick=ident:b " in text


def test_compact_is_the_default_the_absent_params_on_one_line_the_heading_holds_the_rest():
    params, notes = split_help(_params("q=x&pick=ident:a"))
    assert params == {"q": ["x"], "pick": ["ident:a"]} and not notes and split_help(_params("help=1"))[1]
    text = _render("q=x&pick=ident:a", Window((), at_head=True, at_end=True), notes)
    assert (
        "?q=x&pick=ident:a\n\n"
        "Not applied: channel=, prio=, level=, boot=, exclude=, since=, until=, re=, match=, at=, cursor=, top=, refresh=, fields=, cols=, open=\n"
        "Add &cols=time,unit,_PID,msg for your own columns and order: time,prio,ident,pid,unit,msg or any journal field.\n"
        "Add &help=1 to print help. ?open=manual: how to query, every column. ?open=census: the journal's statistics. ?open=channels: the saved views.\n\n"
    ) in text
    assert "case-insensitive" not in text


@pytest.mark.parametrize("bad", ["help=2", "help=", "help=0&help=1"])
def test_a_bad_help_raises(bad):
    with pytest.raises(ValueError, match="help"):
        split_help(_params(bad))


def test_no_params_is_the_tail_and_the_bare_url():
    text = _render("", Window((), at_head=True, at_end=True))
    assert text.startswith("# Journal of demo: the tail, no filter, read 2026-12-09T09:00:00.000Z\n\nhttp://journal.example/view.md\n")


def test_the_marked_line_gets_an_arrow_the_others_its_width():
    lines = (_line("c1", "plain"), _line("c2", "has ``` inside", mark="1"))
    text = _render("cursor=c2", Window(lines, at_head=True, at_end=True, focus="c2"))
    assert "\n  2026-12-02T16:51:48.123Z err     sshd[42]: plain\n▶ 2026-12-02T16:51:48.123Z err     sshd[42]: has ``` inside\n" in text


def test_no_lines_is_the_text_no_lines():
    assert _render("q=nothing", Window((), at_head=True, at_end=True)).endswith("No lines.\n")


def test_the_tail_is_read_whole_through_the_shared_search_and_its_search_closed():
    index = RamIndex(Budget(1 << 30, "test"))
    query, start = from_query_string("q=no+line+says+this+7f3a9c&q=nor+this+one+7f3a9c", no_channel)
    lines = read_view_window(index, query, start, ())
    assert lines.lines == () and index.searches == {}


def test_fields_split_off_as_names_and_a_bad_list_raises():
    assert split_fields(_params("q=x&fields=_PID,_COMM,TASK_ID")) == ({"q": ["x"]}, ("_PID", "_COMM", "TASK_ID"))
    assert split_fields(_params("q=x")) == ({"q": ["x"]}, ())
    assert split_fields(_params("fields=")) == ({}, ())
    for bad in ("fields=_pid", "fields=A-B", "fields=A&fields=B"):
        with pytest.raises(ValueError, match="fields"):
            split_fields(_params(bad))


def test_each_line_ends_with_its_fields_an_absent_one_empty():
    line = _line("c1", "Failed password", _COMM="sshd-session", TASK_ID="")
    text = _render("fields=_COMM,TASK_ID", Window((line,), at_head=True, at_end=True), fields=("_COMM", "TASK_ID"))
    assert text.startswith("# Journal of demo: fields=_COMM,TASK_ID, read "), "the commas as typed"
    assert text.endswith("sshd[42]: Failed password | _COMM=sshd-session | TASK_ID=\n")


def test_the_fields_are_read_at_each_lines_cursor_from_the_host_journal():
    query, start = from_query_string("boot=all", no_channel)
    window = read_view_window(None, query, start, ("_PID", "__NO_SUCH_FIELD", "MESSAGE"))
    assert window.lines
    for line in window.lines[-50:]:
        assert line.attrs["_PID"] == line.attrs["pid"] and line.attrs["__NO_SUCH_FIELD"] == ""
        assert line.attrs["MESSAGE"] == line.attrs["msg"], "one line, as msg is"


def test_a_pick_on_any_field_filters_the_host_journal_by_it():
    query, start = from_query_string("boot=all&pick=_COMM%3Asystemd", no_channel)
    window = read_view_window(None, query, start, ("_COMM",))
    assert window.lines
    assert {line.attrs["_COMM"] for line in window.lines} == {"systemd"}


def test_cols_split_off_in_their_order_and_a_bad_list_raises():
    assert split_columns(_params("q=x&cols=msg,_PID,time")) == ({"q": ["x"]}, ("msg", "_PID", "time"))
    assert split_columns(_params("cols=&fields=_PID")) == ({"fields": ["_PID"]}, ())
    for bad in ("cols=message", "cols=A-B", "cols=msg&cols=time", "cols=msg&fields=_PID"):
        with pytest.raises(ValueError, match="cols"):
            split_columns(_params(bad))


def test_cols_are_the_only_columns_in_their_order_under_a_row_of_names():
    line = _line("c1", "Failed password", TASK_ID="")
    text = _render("cols=msg,TASK_ID,prio,time", Window((line,), at_head=True, at_end=True), columns=("msg", "TASK_ID", "prio", "time"))
    assert text.endswith("Z\n\nmsg\tTASK_ID\tprio\ttime\nFailed password\t\terr\t2026-12-02T16:51:48.123Z\n")


def test_every_view_column_has_a_value_and_a_tab_in_one_splits_no_row():
    line = _line("c1", "x", ident="a\tb")
    row = _render("", Window((line,), at_head=True, at_end=True), columns=VIEW_COLUMNS).splitlines()[-1]
    assert row.split("\t") == ["2026-12-02T16:51:48.123Z", "err", "a b", "42", "sshd.service", "x"]


def test_the_marked_row_keeps_its_arrow_and_the_names_its_width():
    lines = (_line("c1", "plain"), _line("c2", "here", mark="1"))
    text = _render("cursor=c2", Window(lines, at_head=True, at_end=True, focus="c2"), columns=("pid", "msg"))
    assert text.endswith("\n  pid\tmsg\n  42\tplain\n▶ 42\there\n")


def test_a_line_names_its_machine_only_where_the_journal_holds_several():
    window = Window((_line("c1", "Failed password"),), at_head=True, at_end=True)
    assert _render("", window, many_machines=True).splitlines()[-1].endswith("Z err     iris sshd[42]: Failed password")
    assert _render("", window).splitlines()[-1].endswith("Z err     sshd[42]: Failed password")
