# SPDX-License-Identifier: AGPL-3.0-only
"""channel_form.py — the channel edit window's form: the open channel's settings and rules.

| node, in <panel class="Form">        | what                                                        |
|--------------------------------------|-------------------------------------------------------------|
| <label>                              | the heading; the rules' note                                |
| <export name="notes" title= href=>   | beside the heading: the channel's notes, how many, as text  |
| <control name= class="… FormSubmit"> | at the heading line's end: delete, archive; after delete:   |
|                                      | keep, delete_now; over a built-in channel create alone      |
| <option_button name="save">          | after them: save, the open channel changed; under ▾ create, |
|                                      | a new one                                                   |
| <control id= class="… TextInput">    | title, since, columns                                       |
| <control id= class="… SelectInput">  | level, mark_sorted, boot                                    |
| <editor id="rules">                  | a rule a line, as a URL's params (RULE_PARAMS)              |
| <editor id="markers">                | a marker a line: its level, then a rule                     |

BUILT IN  All, Default and Unsorted are not to be changed: over one of them the window makes a new
          channel, its rule the page's filter.
NOISE     over excludes alone it is what they hide, at level noise.
VALUES    each field's text by its id (SETATT), read at a press.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from gannet.vdom.form import select_input
from gannet.vdom.option_button import OptionButton
from gannet.vdom.text_editor import editor
from gannet.vdom.vdom import VDOM, VTEXT
from journalist.channel_grid import compose_channel_title
from journalist.channels import ChannelSettings, Level
from journalist.source import ALL_PRIORITIES, BUILT_IN_NAMES, NOISE_LEVEL, Channel, Marker, Query, Rule, compose_channel_name
from journalist.view_url import marker_from_text_line, marker_to_text_line, rule_from_query_string, rule_to_text_line


def compose_filter_rule(query: Query) -> Rule:
    """The page's filter; picks count only while filtered."""
    return Rule(
        priorities=query.priorities,
        picks=query.picks if query.filtered else frozenset(),
        excludes=query.excludes,
        greps=query.greps,
        grep_regex=query.grep_regex,
        match_all=query.match_all,
    )


def is_noise_filter(query: Query) -> bool:
    """Lines excluded and nothing else picked: what was excluded is the subject, not the rest."""
    rule = compose_filter_rule(query)
    return bool(rule.excludes) and not rule.picks and not rule.greps and rule.priorities == ALL_PRIORITIES


def list_noise_values(query: Query) -> dict[str, str]:
    excludes, rule = sorted(query.excludes), compose_filter_rule(query)
    return {
        "title": ", ".join(value for _, value in excludes),
        "level": NOISE_LEVEL,
        "mark_sorted": "yes",
        "boot": "all",
        "since": "",
        "columns": "",
        "rules": "\n".join(
            rule_to_text_line(replace(rule, picks=frozenset({pair}), excludes=frozenset()))
            for pair in excludes
        ),
        "markers": "",
    }


def list_form_values(query: Query, levels: tuple[Level, ...]) -> dict[str, str]:
    """What the fields open with, by their ids."""
    channel = query.channel
    if channel.id in BUILT_IN_NAMES:
        if is_noise_filter(query):
            return list_noise_values(query)
        return {
            "title": "",
            "level": [level.id for level in levels if level.id != NOISE_LEVEL][-1],
            "mark_sorted": "no",
            "boot": "this" if query.this_boot else "all",
            "since": "",
            "columns": "",
            "rules": rule_to_text_line(compose_filter_rule(query)),
            "markers": "",
        }
    return {
        "title": channel.title,
        "level": channel.level,
        "mark_sorted": "yes" if channel.mark_sorted else "no",
        "boot": "this" if channel.this_boot else "all",
        "since": channel.since,
        "columns": ",".join(channel.columns),
        "rules": "\n".join(map(rule_to_text_line, channel.rules)),
        "markers": "\n".join(map(marker_to_text_line, channel.markers)),
    }


class ChannelForm:
    """Made at each opening of the window."""

    def __init__(self, query: Query, levels: tuple[Level, ...], count_notes: Callable[[int], int]):
        channel = query.channel
        self.channel_id: int = channel.id
        self.values: dict[str, str] = list_form_values(query, levels)
        self.panel: VDOM = VDOM(b'<panel class="Form" name="channel_form">')
        self.build_fields(channel, levels, channel.id in BUILT_IN_NAMES and is_noise_filter(query), count_notes)

    def build_fields(self, channel: Channel, levels: tuple[Level, ...], noise: bool, count_notes: Callable[[int], int]) -> None:
        panel, values = self.panel, self.values
        built_in = channel.id in BUILT_IN_NAMES
        if noise:
            heading, button = "Noise: the lines you excluded. Default will not show them again.", "Hide them from Default"
        elif built_in:
            heading, button = f"New channel ({channel.title} is built in, not to be changed)", "Create the channel"
        else:
            heading, button = compose_channel_title(channel), "Save as new channel"
        VDOM(b'<label name="heading">', VTEXT(heading), parent=panel)
        if built_in:
            create = VDOM(b'<control class="FormElement FormSubmit" name="create" title="">', parent=panel)
            create.tag.set_attrs(title=button)
        else:
            notes = VDOM(b'<export name="notes" title="" href="">', parent=panel)
            notes.tag.set_attrs(title=f"notes: {count_notes(channel.id)}", href=f"channel/{compose_channel_name(channel.id)}/notes")
            self.show_channel_actions()
            save = OptionButton(panel, "Save", (("save", "Save"), ("create", button)), not_in_menu=("save",))
            save.node.tag.write_attr("name", "save")
        self.add_text_input("title", "name", "")
        panel.xpath('control[@name="title"]').tag.write_attr("autofocus", "1")  # the window's first focus: not a button
        select_input(
            panel,
            "level",
            "priority",
            [(level.id, level.title) for level in levels],
            values["level"]
        )
        select_input(
            panel,
            "mark_sorted",
            "mark_sorted",
            [("no", "no: it only observes its lines"), ("yes", "yes: its lines leave Unsorted")],
            values["mark_sorted"]
        )
        select_input(panel, "boot", "boot", [("this", "this boot"), ("all", "all boots")], values["boot"])
        self.add_text_input("since", "since", "-24h, -7d, 2026-12-01; empty: no bound")
        self.add_text_input("columns", "columns in view.md", "time,ident,msg; empty: the usual line")

        VDOM(b'<label name="rules_note">', VTEXT("rules, one a line; a line of the journal is in the channel when any of them matches"), parent=panel)
        editor(panel, "rules", "textarea", values["rules"])
        VDOM(
            b'<label name="rules_example">',
            VTEXT("e.g. prio=err&pick=ident:kernel, or level=err&level=info (those two alone), or pick=unit:sshd.service&q=failed, or q=nvme|ata&re=1"),
            parent=panel
        )
        VDOM(
            b'<label name="markers_note">',
            VTEXT(
                "status markers, one a line: a level, then a rule; the first that matches a line sets its level, "
                "else the line's own priority is it"
            ),
            parent=panel
        )
        editor(panel, "markers", "textarea", values["markers"])
        VDOM(
            b'<label name="markers_example">',
            VTEXT("e.g. err q=failed, or warning q=timeout, or good q=sync finished. emerg to err: red, warning: amber, good: green"),
            parent=panel
        )

    def show_channel_actions(self) -> None:
        self.put_action_buttons(
            VDOM(b'<control class="FormElement FormSubmit" name="delete" title="Delete">'),
            VDOM(b'<control class="FormElement FormSubmit" name="archive" title="Archive">')
        )

    def show_delete_confirm(self) -> None:
        """keep stands where delete stood: a double click deletes nothing."""
        self.put_action_buttons(
            VDOM(b'<control class="FormElement FormSubmit" name="keep" title="Keep">'),
            VDOM(b'<control class="FormElement FormSubmit" name="delete_now" title="Yes, delete">')
        )

    def put_action_buttons(self, *buttons: VDOM) -> None:
        """What is done to the channel, not to its fields: after the notes, before save."""
        old_buttons = [
            node
            for node in self.panel.nested
            if node.tag.attr("name") in ("archive", "delete", "delete_now", "keep")
        ]
        self.panel.remove_child(*old_buttons)
        notes = self.panel.xpath("export")
        self.panel.append_child(*buttons, index=self.panel.nested.index(notes) + 1)

    def add_text_input(self, name: str, title: str, placeholder: str) -> None:
        field = VDOM(f'<control class="FormElement TextInput" id="{name}">'.encode(), parent=self.panel)  # id in the tag: vdom_id
        field.tag.set_attrs(
            name=name,
            title=title,
            value=self.values[name],
            placeholder=placeholder,
        )

    def write_value(self, name: str, value: str) -> None:
        assert name in self.values, f"a value of {name!r}"
        self.values[name] = value

    def read_settings(self) -> ChannelSettings:
        return ChannelSettings(**{
            name: value
            for name, value in self.values.items()
            if name not in ("rules", "markers")
        })

    def read_rules(self) -> tuple[Rule, ...]:
        """ValueError: a line that is no rule."""
        return tuple(
            rule_from_query_string(line)
            for line in self.values["rules"].splitlines()
            if line.strip()
        )

    def read_markers(self) -> tuple[Marker, ...]:
        """ValueError: a line that is no marker."""
        return tuple(
            marker_from_text_line(line)
            for line in self.values["markers"].splitlines()
            if line.strip()
        )
