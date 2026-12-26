# SPDX-License-Identifier: AGPL-3.0-only
"""The agent's page: each channel in the list its status and its fix notes put it in, no approval but a stored one."""

from __future__ import annotations

from dataclasses import replace

import pytest

from journalist.census import ChannelCount, StoreCount
from journalist.channels import FixNote, WorkflowPrefixes, WorkflowTemplate
from journalist.source import Channel, Marker
from journalist.view_url import rule_from_query_string
from journalist.workflow_md import WORKFLOW_TEMPLATE, BadWorkflowTemplate, choose_channel_action, choose_workflow_template, compose_channel_brief, drop_default_prefixes, fill_default_prefixes, render_agent_workflow

_RULE = rule_from_query_string("q=x")
_CHANNEL = Channel(1, "Disk", "top-priority", True, False, 0, 0, True, (), (_RULE,), markers=(Marker("good", _RULE),))


def _note(state: str, number: int = 7, channel: int = 1) -> FixNote:
    return FixNote(channel, number, 1_000_000, "Fix", "The disk is full.\nmore", state, 2_000_000)


@pytest.mark.parametrize("level, is_good, states, action", [
    ("top-priority", False, (), "unplanned"),
    ("top-priority", False, ("waiting",), "waiting"),
    ("top-priority", False, ("waiting", "approved"), "approved"),
    ("top-priority", False, ("blocked",), "blocked"),
    ("top-priority", True, ("approved",), "dormant"),
    ("top-priority", True, ("waiting", "revise"), "revise"),
    ("top-priority", False, ("waiting", "revise"), "revise"),
    ("noise", False, ("approved",), "noise"),
])
def test_the_action_follows_the_status_and_the_notes(level, is_good, states, action):
    notes = tuple(_note(state) for state in states)
    assert choose_channel_action(replace(_CHANNEL, level=level), is_good, notes) == action


@pytest.mark.parametrize("title, count, status, action", [
    ("Disk", ChannelCount(5, 0, 9, 1, (1,), "good"), "good", "dormant"),
    ("Disk", ChannelCount(5, 0, 9, 1, (1,), "info"), "info", "unplanned"),
    ("Disk", ChannelCount(0, 0, 0, 0, (0,), ""), "none", "unplanned"),
    ("Poor Logging", ChannelCount(0, 0, 0, 0, (0,), ""), "none", "dormant"),
    ("Poor Logging", ChannelCount(5, 0, 9, 1, (1,), "warning"), "warning", "unplanned"),
    ("Disk", StoreCount(5, 9), "counting", "counting"),
    ("Disk", None, "counting", "counting"),
])
def test_only_a_good_line_makes_a_channel_dormant_but_poor_logging_is_good_empty(title, count, status, action):
    brief = compose_channel_brief(replace(_CHANNEL, title=title), count, ())
    assert (brief.status, brief.action) == (status, action)


@pytest.mark.skipif(not WORKFLOW_TEMPLATE.is_file(), reason="a public release has no template")
def test_the_page_puts_each_channel_in_its_list_and_the_approvals_in_their_table():
    channels = (_CHANNEL, replace(_CHANNEL, id=2, title="A|B", markers=()))
    counts = {
        1: ChannelCount(5, 0, 9, 3, (3,), "err"),
        2: ChannelCount(5, 0, 9, 1, (1,), "warning"),
    }
    page = render_agent_workflow("http://host", "box", 3_000_000, counts, channels, [_note("approved"), _note("waiting", 8, 2)],
                                 (choose_workflow_template(WorkflowTemplate("", "")),))
    run, waits = page.split("### Run:")[1].split("###")[0], page.split("### Waits for")[1].split("###")[0]
    assert "**Channel 1: Disk**: status err" in run and "note 7 [approved] Fix: The disk is full.\n" in run
    assert "**Channel 2: A|B**" in waits and "Channel 1" not in waits
    assert "| 1 | Disk | 7 | 1970-01-01T00:00:01.000Z | 1970-01-01T00:00:02.000Z |  |\n" in page
    assert "| 8 |" not in page, "a note that waits is no approval"
    assert "2 A|B: NO GREEN FLAG" in page
    assert "{{" not in page and "{%" not in page and "journalist.lan" not in page
    assert page.count("<!-- LIVE -->\n") == page.count("<!-- END LIVE -->\n") == 3


def _render(body: str) -> str:
    return render_agent_workflow("http://host", "box", 3_000_000, {}, (_CHANNEL,), [], (WorkflowTemplate("Mine", body),))


def test_the_owners_template_is_the_page_with_its_live_parts_filled():
    assert _render("Obey: <b> & {{ host }}\n{% for brief in briefs %}\n{{ brief.channel.title }}\n{% endfor %}\n") == "Obey: <b> & box\nDisk\n"


def test_the_templates_stand_one_under_the_other_and_an_error_names_its_own():
    templates = (WorkflowTemplate("Proactive", "Act on {{ host }}\n"), WorkflowTemplate("Mine", "Work\n"))
    assert render_agent_workflow("", "box", 0, {}, (), [], templates) == "Act on box\n\nWork\n"
    with pytest.raises(BadWorkflowTemplate, match="'Asks first', line 1"):
        render_agent_workflow("", "box", 0, {}, (), [], (WorkflowTemplate("Asks first", "{{ nope }}"), templates[1]))


@pytest.mark.skipif(not WORKFLOW_TEMPLATE.is_file(), reason="a public release has no template")
def test_a_prefix_left_as_its_default_or_emptied_is_stored_as_the_default():
    default = fill_default_prefixes(WorkflowPrefixes("", "", "asking"))
    assert "mode: proactive" in default.proactive and "mode: ask first" in default.asking
    assert drop_default_prefixes(default) == WorkflowPrefixes("", "", "asking")
    assert drop_default_prefixes(replace(default, proactive=" \n", asking="mine")) == WorkflowPrefixes("", "mine", "asking")
    for body in (default.proactive, default.asking):
        assert "{{" not in _render(body)


@pytest.mark.parametrize("body, message", [
    ("a\n{% if %}", "'Mine', line 2: TemplateSyntaxError"),
    ("a\nb\n{{ nope }}", "'Mine', line 3: UndefinedError: 'nope' is undefined"),
    ("{{ 1 // 0 }}", "'Mine', line 1: ZeroDivisionError"),
    ("{{ ''.__class__.__mro__ }}", "'Mine', line 1: SecurityError"),
    ("{{ briefs[0].list_notes.__globals__ }}", "'Mine', line 1: SecurityError"),
    ("{% include 'AgentWorkflow.md.j2' %}", "'Mine', line 1: TypeError"),
])
def test_a_template_that_does_not_render_or_reaches_into_python_is_refused_by_its_line(body, message):
    with pytest.raises(BadWorkflowTemplate, match=message):
        _render(body)
