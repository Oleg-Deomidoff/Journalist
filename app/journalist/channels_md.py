# SPDX-License-Identifier: AGPL-3.0-only
"""channels_md.py — the channels for a program: view.md?open=channels, and what a POST makes.

POST     /channel               title=, level=, mark_sorted=, a channel's settings (boot=, since=, cols=) and its
                                first rule (RULE_PARAMS but level=: here it is the channel's)
         /channel/<n>/rule      one more rule
         /channel/<n>/marker    level=, a marker's, and its rule: one more, after those there
PARAMS   in the URL or in the body as a form, one of the two.
REPLY    the channel, its newest lines, and the channels those lines are in as well.
FOREIGN  a browser names the page a POST comes from (Origin): one of another site is refused, or any
         page open in a browser here could write channels.
"""

from __future__ import annotations

from collections import Counter
from typing import Iterable, Mapping, Sequence
from urllib.parse import parse_qs, urlsplit

from systemd import journal

from gannet.vdom.server.scroll_ninja import Line, Window
from gannet.websocket.file_reply import PageRequest
from journalist.census import Counts, StoreCount
from journalist.channels import ChannelSettings, Level
from journalist.open_md import compose_table
from journalist.source import BUILT_IN_CHANNELS, MERGE_FLAGS, Channel, ChannelMatcher, Rule
from journalist.view_md import compose_text_line, list_channel_notes
from journalist.view_url import RULE_PARAMS, format_time, read_single_param, rule_from_params, rule_to_query_string

SETTING_PARAMS = {
    "title",
    "level",
    "mark_sorted",
    "boot",
    "since",
    "cols",
}


def is_foreign_post(request: PageRequest) -> bool:
    return is_foreign_origin(request.headers)


def is_foreign_origin(headers: Mapping[str, str]) -> bool:
    """headers: a POST's or a WebSocket's, names lowercase. No Origin: a program, not a browser."""
    origin = headers.get("origin")
    return origin is not None and urlsplit(origin).netloc != headers.get("host")


def read_post_params(request: PageRequest) -> Mapping[str, Sequence[str]]:
    if request.query and request.body:
        raise ValueError("channel: params in the URL and in the body: one of the two")
    return request.query or parse_qs(request.body.decode(), keep_blank_values=True)


def read_new_channel(params: Mapping[str, Sequence[str]]) -> tuple[ChannelSettings, Rule]:
    """A POST's channel and its first rule."""
    if unknown := set(params) - RULE_PARAMS - SETTING_PARAMS:
        raise ValueError(f"channel: unknown params {sorted(unknown)}")
    settings = ChannelSettings(
        title=read_single_param(params, "title", ""),
        level=read_single_param(params, "level", ""),
        boot=read_single_param(params, "boot", "all"),
        since=read_single_param(params, "since", ""),
        columns=read_single_param(params, "cols", ""),
        mark_sorted=read_single_param(params, "mark_sorted", "no"),
    )
    rule = rule_from_params({
        name: values
        for name, values in params.items()
        if name in RULE_PARAMS - SETTING_PARAMS
    })
    return settings, rule


def count_line_channels(lines: Iterable[Line], channels: tuple[Channel, ...]) -> Counter:
    """How many of the lines each channel holds, each read again at its cursor: for a worker."""
    matcher = ChannelMatcher(channels)
    shared: Counter = Counter()
    reader = journal.Reader(MERGE_FLAGS)
    try:
        for line in lines:
            reader.seek_cursor(line.cursor)
            reader._next()
            shared.update(matcher.list_line_channels(reader._get_all()))
    finally:
        reader.close()
    return shared


def render_channel_summary(url: str, channel: Channel, window: Window, others: tuple[Channel, ...], many_machines: bool) -> str:
    """window: the channel's newest lines, by its own settings; others: every other channel."""
    lines = window.lines
    checked = lines[-200:]
    shared = count_line_channels(checked, others) if others and lines else Counter()
    size = f"{len(lines)}, all of them" if window.at_head else f"more than {len(lines)}"
    span = f", {format_time(int(lines[0].attrs['ts']))} to {format_time(int(lines[-1].attrs['ts']))}" if lines else ""
    overlaps = compose_table(
        ("lines", "channel", "level", "title"),
        [
            (shared[other.id], other.id, other.level, other.title)
            for other in others
            if shared[other.id]
        ]
    )
    return "\n".join([
        f"# Channel {channel.id}: {channel.title}",
        "",
        f"Its lines: {url}?channel={channel.id} . Every channel with its counts: {url}?open=channels .",
        "",
        *list_channel_notes(channel),
        f"Lines, by its boot= and since=: {size}{span}",
        "",
        "## The newest, at most 10",
        "",
        *(
            compose_text_line(line, (), many_machines)
            for line in lines[-10:]
        ),
        "",
        f"## Other channels holding its newest {len(checked)} lines",
        "",
        *(overlaps if len(overlaps) > 2 else ["None.", ""]),
    ])


def render_channels(url: str, host: str, read_us: int, counts: Counts, levels: list[Level], channels: tuple[Channel, ...],
                    note_counts: Mapping[int, int]) -> str:
    """note_counts: by channel, one with none not in it."""
    rows = []
    for channel in channels:
        count = counts.channels.get(channel.id)
        figures = ("counting", "counting", "counting", "") if count is None else (
            *count.list_figures(),
            format_time(count.last_us) if count.last_us else "",
        )
        rules = " OR ".join(map(rule_to_query_string, channel.rules))
        checked = "yes" if channel.checked else "no"
        status = "counting" if count is None or isinstance(count, StoreCount) else count.status
        mark_sorted = "yes" if channel.mark_sorted else "no"
        rows.append((channel.id, channel.level, *figures, mark_sorted, checked, channel.title, rules, note_counts.get(channel.id, 0), status))

    built_in_figures = {}
    for name, channel in BUILT_IN_CHANNELS.items():
        count = counts.channels.get(channel.id)
        _, day, total = ("", "counting", "counting") if count is None else count.list_figures()
        built_in_figures[name] = f"{total}, in the last 24 hours: {day}, notes: {note_counts.get(channel.id, 0)}. Read them: {url}?channel={name}"
    table = compose_table(
        ("channel", "level", "new", "day", "total", "last", "mark_sorted", "checked", "title", "rules", "notes", "status"),
        rows
    )
    return "\n".join([
        f"# Channels of the journal of {host}, read {format_time(read_us)}",
        "",
        "A channel is a saved view: its rules pick lines out of the journal, its level says how much they matter.",
        f"Its lines: {url}?channel=NUMBER . How to add one: {url}?open=manual",
        "",
        "Levels, the most important first: " + ", ".join(level.id for level in levels),
        "",
        "new: lines since the owner last had it open in the page; a read of view.md changes nothing. day: the last 24 hours.",
        "new, day, total: every boot and machine, whatever the channel's boot= and since=. checked: the owner has looked at it.",
        "mark_sorted: yes, its lines leave the unsorted ones; no, it only observes them.",
        "status: the most severe level of its lines in the last 24 hours, by its markers, else by their priority; good: a good marker's line came after the last warning or worse.",
        f"notes: texts on the channel, findings of programs and people: {url.removesuffix('/view.md')}/channel/NUMBER/notes . Read them before you look into a channel.",
        "",
        *(table if rows else ["No channel yet.", ""]),
        "Built in, not to be changed:",
        f"All, every line: {built_in_figures['all']}",
        f"Default, a view with no channel=, all but the lines of noise channels: {built_in_figures['default']}",
        f"Unsorted, lines in no channel with mark_sorted: {built_in_figures['unsorted']}",
        "",
    ])
