# SPDX-License-Identifier: AGPL-3.0-only
"""The open= pages: the manual's claims hold against the endpoint's own parsers; both from Counts alone."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

from dataclasses import replace

import pytest

from journalist.census import Counts, FieldCount, list_counted_values
from journalist.open_md import COLUMN_NOTES, OPEN_PAGE_NAMES, describe_count_state, render_census, render_manual
from journalist.view_md import PARAM_NOTES, VIEW_COLUMNS, split_columns, split_fields, split_help, split_open
from journalist.source import compose_built_in_channel
from journalist.view_url import from_params, parse_time


def no_channel(channel_id: int):
    return compose_built_in_channel(channel_id, ())

URL = "http://journal.example/view.md"
READ = parse_time("2026-12-23T09:00:00Z")


def _counts(progress: float = 1.0) -> Counts:
    tally = {
        ("now", 3, "", ""): 2,
        ("now", 6, "", ""): 10,
        ("old", 6, "", ""): 5,
        ("now", 3, "_SYSTEMD_UNIT", "sshd.service"): 2,
        ("old", 6, "_SYSTEMD_UNIT", "sshd.service"): 1,
        ("now", 6, "SYSLOG_FACILITY", "4"): 3,
        **{("now", 6, "_SYSTEMD_UNIT", f"session-{n}.scope"): 1 for n in range(6)},
        **{("now", 6, "SYSLOG_IDENTIFIER", f"app-{n}"): 1 for n in range(4)},
    }
    fields = {"MESSAGE": FieldCount(17, "hello"), "TASK_ID": FieldCount(3, "t-1")}
    return Counts(tally, list_counted_values(tally), "now", progress, READ, fields)


def test_every_url_in_the_manual_is_one_the_endpoint_takes():
    urls = re.findall(rf"{re.escape(URL)}\?\S+", render_manual(URL))
    assert len(urls) >= 9
    for url in urls:
        params, page = split_open(parse_qs(urlsplit(url).query, keep_blank_values=True), OPEN_PAGE_NAMES)
        params, _ = split_help(params)
        params, columns = split_columns(params)
        params, _ = split_fields(params)
        from_params(params, no_channel)


def test_the_manual_names_every_param_and_every_column():
    text = render_manual(URL)
    for name, _ in PARAM_NOTES:
        assert f"- `{name}=`" in text
    for name in VIEW_COLUMNS:
        assert re.search(rf"^{name}\t", text, re.M)
    assert "\nMESSAGE\tthe text; msg is it on one line\n" in text


def test_the_manual_names_the_workflow_page_only_where_it_is(monkeypatch, tmp_path):
    line = f"\n- {URL.removesuffix('/view.md')}/AgentWorkflow.md : "
    assert line in render_manual(URL)
    monkeypatch.setattr("journalist.open_md.WORKFLOW_TEMPLATE", tmp_path / "AgentWorkflow.md.j2")
    assert "AgentWorkflow" not in render_manual(URL)


def test_the_manual_is_the_same_text_at_every_address():
    other = "https://logs.example:8443/view.md"
    assert render_manual(other).replace(other.removesuffix("/view.md"), URL.removesuffix("/view.md")) == render_manual(URL)


def test_a_known_column_no_line_carries_is_in_the_census_only_while_the_count_goes_on():
    assert "\t_COMM\t" not in render_census(URL, "demo", READ, _counts(), describe_count_state(_counts()))
    text = render_census(URL, "demo", READ, _counts(progress=0.4), describe_count_state(_counts(progress=0.4)))
    assert "NOT COMPLETE: the census has counted 40% " in text
    for name in COLUMN_NOTES:
        assert f"\t{name}\t" in text


def test_the_census_counts_by_priority_boot_and_value_and_folds_a_shape():
    text = render_census(URL, "demo", READ, _counts(), describe_count_state(_counts()))
    assert "Lines: 17, this boot 12. " in text and "Boots: 2. This boot: now" in text
    assert "\n2\t2\terr\n" in text and "\n15\t10\tinfo\n" in text
    assert "\n6\t6\t0\t6\tsession-*.scope\n3\t2\t2\t1\tsshd.service\n" in text
    assert "\n1\t1\t0\t1\tapp-0\n" in text, "four of a shape stay apart"
    assert "\n3\t3\t0\t4\tauth\n" in text
    assert "\n12\t2\tnow\n5\t0\told\n" in text
    assert "\n17\tMESSAGE\thello\n" in text


def test_an_empty_journal_has_a_census():
    empty = Counts({}, list_counted_values({}), "now", 1.0, 0, {})
    assert render_census(URL, "demo", READ, empty, describe_count_state(empty)).startswith("# ")


def test_open_is_one_of_the_pages_and_alone():
    assert split_open({"q": ["x"]}, OPEN_PAGE_NAMES) == ({"q": ["x"]}, "")
    assert split_open({"open": ["census"]}, OPEN_PAGE_NAMES) == ({}, "census")
    for bad in ({"open": ["help"]}, {"open": ["manual", "census"]}, {"open": ["manual"], "prio": ["err"]}):
        with pytest.raises(ValueError, match="open"):
            split_open(bad, OPEN_PAGE_NAMES)


def test_a_count_that_began_at_the_store_says_which_lines_are_missing():
    state = describe_count_state(replace(_counts(progress=0.4), from_store=True))
    assert "since the last count" in state and " 40% " in state
    assert "counted every line" in describe_count_state(replace(_counts(), from_store=True))
