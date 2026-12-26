# SPDX-License-Identifier: AGPL-3.0-only
"""workflow_md.py — GET /AgentWorkflow.md: the agent's instructions, and this server's channels as its brief.

TEMPLATE  Jinja, filled at each read: the file, or the owner's own, written in the page.
PREFIX    the active mode's text, above the template.
SANDBOX   the page has no login: a template must not reach Python.
UNFIXED   a channel whose status is not good: its green line did not come, or a warning came after it.
          Poor Logging is good while empty. Noise is no task.
ABSENT    a public release has no template: the address is 404.
"""

from __future__ import annotations

import traceback
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Mapping

from jinja2 import StrictUndefined, TemplateSyntaxError
from jinja2.sandbox import SandboxedEnvironment

from journalist.census import ChannelCount, StoreCount
from journalist.channels import NOTE_STATES, ChannelsDBWriting, FixNote, WorkflowPrefixes, WorkflowTemplate
from journalist.source import NOISE_LEVEL, Channel
from journalist.view_url import format_time, rule_to_query_string

WORKFLOW_TEMPLATE = Path(__file__).parent / "AgentWorkflow.md.j2"


class BadWorkflowTemplate(ValueError):
    """Its message says where."""


@dataclass(frozen=True)
class ChannelBrief:
    channel: Channel
    status: str  # as ?open=channels has it, "none": no line in 24 hours
    day_lines: int | str
    last_us: int  # 0: no line
    fix_notes: tuple[FixNote, ...]
    action: str  # which of the template's lists it is in

    def list_notes(self, state: str) -> list[FixNote]:
        return [note for note in self.fix_notes if note.state == state]

    def list_green_rules(self) -> list[str]:
        return [
            rule_to_query_string(marker.rule)
            for marker in self.channel.markers
            if marker.level == "good"
        ]


def compose_channel_brief(channel: Channel, count: ChannelCount | StoreCount | None, fix_notes: tuple[FixNote, ...]) -> ChannelBrief:
    """count: None or a StoreCount until this run has counted."""
    if count is None or isinstance(count, StoreCount):
        action = "noise" if channel.level == NOISE_LEVEL else "counting"
        return ChannelBrief(channel, "counting", "counting", 0, fix_notes, action)

    _, day_lines, _ = count.list_figures()
    status = count.status or "none"
    is_good = status == "good" or (channel.title == ChannelsDBWriting.POOR_LOGGING_TITLE and status == "none")
    return ChannelBrief(channel, status, day_lines, count.last_us, fix_notes, choose_channel_action(channel, is_good, fix_notes))


def choose_channel_action(channel: Channel, is_good: bool, fix_notes: tuple[FixNote, ...]) -> str:
    """What an agent does with it now; an approved fix goes before one that waits. A note the owner sent
    back is work on a good channel too."""
    if channel.level == NOISE_LEVEL:
        return "noise"
    states = {note.state for note in fix_notes}
    if is_good:
        return "revise" if "revise" in states else "dormant"
    return next((state for state in ("approved", "revise", "waiting", "blocked") if state in states), "unplanned")


def choose_workflow_template(newest: WorkflowTemplate) -> WorkflowTemplate:
    return newest if newest.body else WorkflowTemplate(WorkflowTemplate.DEFAULT_TITLE, WORKFLOW_TEMPLATE.read_text())


def read_default_prefix(kind: str) -> str:
    return WORKFLOW_TEMPLATE.with_name(f"AgentWorkflow.{kind}.md.j2").read_text()


def fill_default_prefixes(newest: WorkflowPrefixes) -> WorkflowPrefixes:
    return WorkflowPrefixes(
        newest.proactive or read_default_prefix("proactive"),
        newest.asking or read_default_prefix("asking"),
        newest.active
    )


def drop_default_prefixes(prefixes: WorkflowPrefixes) -> WorkflowPrefixes:
    """As stored: a text left as its default, or emptied, follows the default of the next version."""
    texts = {
        kind: "" if not text.strip() or text == read_default_prefix(kind) else text
        for kind, text in (("proactive", prefixes.proactive), ("asking", prefixes.asking))
    }
    return replace(prefixes, **texts)


def render_agent_workflow(base: str, host: str, read_us: int, counts: Mapping[int, ChannelCount | StoreCount], channels: tuple[Channel, ...],
                          fix_notes: list[FixNote], templates: tuple[WorkflowTemplate, ...]) -> str:
    """base: the server's address; counts: by channel; templates: one under the other. BadWorkflowTemplate: any error of a template's own text."""
    notes_by_channel: dict[int, list[FixNote]] = {}
    for note in fix_notes:
        notes_by_channel.setdefault(note.channel, []).append(note)
    briefs = [
        compose_channel_brief(channel, counts.get(channel.id), tuple(notes_by_channel.get(channel.id, ())))
        for channel in channels
    ]
    environment = SandboxedEnvironment(
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True
    )
    environment.filters["time"] = format_time
    texts = []
    for template in templates:
        try:
            page = environment.from_string(template.body)
            texts.append(page.render(base=base, host=host, read_us=read_us, briefs=briefs, note_states=NOTE_STATES))
        except Exception as exc:
            raise BadWorkflowTemplate(f"template {template.title!r}{describe_error_line(exc)}: {type(exc).__name__}: {exc}") from exc
    return "\n".join(texts)


def describe_error_line(error: Exception) -> str:
    """A syntax error has its own; any other the innermost frame Jinja maps to the template."""
    if isinstance(error, TemplateSyntaxError):
        return f", line {error.lineno}"
    lines = [
        frame.lineno
        for frame in traceback.extract_tb(error.__traceback__)
        if frame.filename == "<template>"
    ]
    return f", line {lines[-1]}" if lines else ""
