# SPDX-License-Identifier: AGPL-3.0-only
"""journal.html's query string: parsed into a Query and a start, written back canonical."""

from __future__ import annotations

import time

import pytest

from journalist.source import DEFAULT_CHANNEL, DEFAULT_LINES, Channel, compose_built_in_channel
from journalist.view_url import (
    format_time, from_query_string, parse_time, rule_from_query_string, rule_to_query_string, rule_to_text_line,
    to_query_string,
)


def no_channel(channel_id: int):
    assert channel_id == DEFAULT_LINES, f"channel {channel_id} read"
    return DEFAULT_CHANNEL


def test_no_params_is_the_unfiltered_tail_of_every_boot():
    query, start = from_query_string("", no_channel)
    assert (query.priorities, query.this_boot, query.filtered, query.since_us, query.until_us) == (range(8), False, False, 0, 0)
    assert start == ""
    assert to_query_string(query) == ""


def test_every_param_round_trips_to_the_canonical_form():
    text = ("prio=err&boot=all&pick=unit%3Asshd.service&pick=ident%3Akernel"
            "&exclude=facility%3A9&since=2026-10-08T14%3A00%3A00.000Z&until=2026-10-08T15%3A00%3A00.000Z")
    query, _ = from_query_string(text, no_channel)
    assert query.priorities == range(4)
    assert query.picks == frozenset({("_SYSTEMD_UNIT", "sshd.service"), ("SYSLOG_IDENTIFIER", "kernel")})
    assert query.excludes == frozenset({("SYSLOG_FACILITY", "9")})
    assert query.filtered, "a link with picks filters unless it says filtered=0"
    assert "filtered" not in to_query_string(query)
    assert "filtered=0" in to_query_string(from_query_string(text + "&filtered=0", no_channel)[0])
    assert from_query_string(to_query_string(query), no_channel)[0] == query


def test_times_take_an_offset_z_naive_utc_or_unix_seconds():
    same = parse_time("2026-10-08T14:00:00Z")
    assert parse_time("2026-10-08T20:00:00+06:00") == same
    assert parse_time("2026-10-08T14:00:00") == same
    assert parse_time(str(same / 1_000_000)) == same
    assert format_time(same) == "2026-10-08T14:00:00.000Z"


def test_at_and_cursor_become_the_start_position():
    assert from_query_string("at=2026-10-08T14:00:00Z", no_channel)[1] == f"t:{parse_time('2026-10-08T14:00:00Z')}"
    assert from_query_string("cursor=s%3Dabc%3Bi%3D1", no_channel)[1] == "c:s=abc;i=1"
    assert from_query_string("top=2026-10-08T14:00:00Z", no_channel)[1] == f"p:{parse_time('2026-10-08T14:00:00Z')}"


def test_a_search_round_trips_and_a_bad_regex_is_refused():
    query, _ = from_query_string("q=fail(ed%7Cure)&re=1", no_channel)
    assert (query.greps, query.grep_regex) == (("fail(ed|ure)",), True)
    assert to_query_string(query) == "q=fail%28ed%7Cure%29&re=1"
    assert from_query_string("q=(", no_channel)[0].greps == ("(",), "plain text: any characters"
    with pytest.raises(ValueError, match="not a regex"):
        from_query_string("q=(&re=1", no_channel)


@pytest.mark.parametrize("bad", ["prio=loud", "boot=yesterday", "pick=host:x", "colour=red", "at=1&cursor=x", "top=1&at=2", "prio=1&prio=2", "level=loud", "level=", "prio=err&level=info"])
def test_a_bad_param_raises_naming_it(bad):
    with pytest.raises(ValueError, match="journal URL"):
        from_query_string(bad, no_channel)


def test_any_journal_field_picks_and_excludes_and_writes_back_by_its_name():
    query, _ = from_query_string("pick=PROJECT_DIR%3A%2Fhome%2Fx%3Ay&exclude=_COMM%3Asshd&pick=unit%3Aa.service", no_channel)
    assert query.picks == frozenset({("PROJECT_DIR", "/home/x:y"), ("_SYSTEMD_UNIT", "a.service")})
    assert query.excludes == frozenset({("_COMM", "sshd")})
    assert "pick=PROJECT_DIR%3A%2Fhome%2Fx%3Ay" in to_query_string(query)
    assert from_query_string(to_query_string(query), no_channel)[0] == query


@pytest.mark.parametrize("bad", ["pick=project_dir%3Ax", "pick=PROJECT-DIR%3Ax", "exclude=PROJECT_DIR"])
def test_a_pick_neither_an_alias_nor_a_field_name_raises(bad):
    with pytest.raises(ValueError, match="pick/exclude"):
        from_query_string(bad, no_channel)


_ALL_BOOTS_DAY = Channel(7, "disk", "top-priority", False, this_boot=False, since_us=5_000_000, visit_us=0, mark_sorted=True, columns=("time", "msg"),
                         rules=(rule_from_query_string("q=nvme"),))


def test_a_channels_settings_hold_until_the_url_replaces_them_and_only_the_difference_is_written():
    query, _ = from_query_string("channel=7&q=hello", {7: _ALL_BOOTS_DAY}.__getitem__)
    assert (query.this_boot, query.since_us, query.greps, query.channel) == (False, 5_000_000, ("hello",), _ALL_BOOTS_DAY)
    assert to_query_string(query) == "channel=7&q=hello"

    query, _ = from_query_string("channel=7&boot=this&since=", {7: _ALL_BOOTS_DAY}.__getitem__)
    assert (query.this_boot, query.since_us) == (True, 0)
    assert to_query_string(query) == "channel=7&boot=this&since="
    assert from_query_string(to_query_string(query), {7: _ALL_BOOTS_DAY}.__getitem__)[0] == query


@pytest.mark.parametrize("bad", ["channel=x", "channel=0", "channel=-1", "channel=1&channel=2", "match=some"])
def test_a_bad_channel_or_match_raises_naming_it(bad):
    with pytest.raises(ValueError, match=bad.split("=")[0]):
        from_query_string(bad, no_channel)


def test_match_all_round_trips_and_means_nothing_for_one_text():
    query, _ = from_query_string("q=a&q=b&match=all", no_channel)
    assert query.match_all and to_query_string(query) == "q=a&q=b&match=all"
    assert to_query_string(from_query_string("q=a&match=all", no_channel)[0]) == "q=a"


@pytest.mark.parametrize("text, written, priorities", [
    ("prio=info", "prio=info", range(7)),
    ("level=info", "level=info", {6}),
    ("level=info&level=err&level=3", "level=err&level=info", {3, 6}),
    ("level=emerg", "level=emerg", {0}),
    ("level=debug", "level=debug", {7}),
    ("prio=debug", "", range(8)),
])
def test_prio_is_that_and_above_and_level_the_named_ones_alone(text, written, priorities):
    query, _ = from_query_string(text, no_channel)
    assert query.priorities == priorities and to_query_string(query) == written


def test_a_time_back_from_now():
    assert abs(parse_time("-24h") - (time.time() - 86400) * 1_000_000) < 5_000_000
    assert abs(parse_time("-90m") - (time.time() - 5400) * 1_000_000) < 5_000_000


def test_a_rule_round_trips_and_takes_filters_alone():
    for priority in ("prio=err", "level=err&level=info"):
        text = priority + "&pick=unit%3Aa.service&exclude=ident%3Ab&q=x&q=y&match=all"
        assert rule_to_query_string(rule_from_query_string(text)) == text
    for bad in ("", "re=1", "boot=all", "q=a&since=-1h", "q=(&re=1"):
        with pytest.raises(ValueError):
            rule_from_query_string(bad)


def test_the_built_in_channels_have_names_and_default_needs_none():
    read_channel = lambda number: compose_built_in_channel(number, ())  # noqa: E731
    for text, written, this_boot in (("", "", False), ("channel=default", "", False), ("boot=this", "boot=this", True), ("channel=all", "channel=all", False),
                                     ("channel=all&boot=this", "channel=all&boot=this", True), ("channel=unsorted", "channel=unsorted", False)):
        query, _ = from_query_string(text, read_channel)
        assert (to_query_string(query), query.this_boot) == (written, this_boot)
    with pytest.raises(ValueError, match="channel"):
        from_query_string("channel=everything", read_channel)


def test_a_rules_line_is_read_back_as_the_same_rule():
    for text in ("prio=err&pick=ident%3Akernel", "q=50%25+a%26b%2Bc%23%3D", "q=a%7Cb&re=1", "q=%1B%5B0m&q=%D0%B0&match=all"):
        rule = rule_from_query_string(text)
        line = rule_to_text_line(rule)
        assert rule_from_query_string(line) == rule and line.isprintable(), line
    assert rule_to_text_line(rule_from_query_string("pick=ident%3Akernel&q=two+words")) == "pick=ident:kernel&q=two words"
