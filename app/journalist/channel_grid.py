# SPDX-License-Identifier: AGPL-3.0-only
"""channel_grid.py — the channels as a live grid: the page's dashboard, over Gannet's TreeGrid.

| row                | its cells                                                                |
|--------------------|--------------------------------------------------------------------------|
| <channel __badge=> | new, day, total, last, mark_sorted, status, rules; the built-in on top   |
| <level> <channel>  | a level's title; its channels below it, none in an empty one              |
| Archive <channel>  | the last, there while it has any, closed at first; no figures             |

CLICK  on a channel posts OpenChannel to the page; on a level opens or closes it (TreeGrid's), an
       empty one stays as it is.
RESTORE  beside an archived channel's name: posts RestoreChannel to the page.
NOTES  the icon beside the name of a channel that has any posts OpenNotes to the page; a raised
       hand in its place, class approval: a note waits for the owner.
DROP   a channel carried onto a level posts MoveChannel to the page; a built-in one is not carried.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import unquote_plus
from zoneinfo import ZoneInfo

from gannet.eqtp import EventQueueThread
from gannet.vdom.component import Component
from gannet.vdom.server.tree_grid import CellAction, CellMenuItem, RowActions, TitleAction, TreeGrid, TreeRow
from gannet.vdom.vdom import VDOM
from journalist.census import Counts
from journalist.channels import Level
from journalist.source import BUILT_IN_CHANNELS, BUILT_IN_NAMES, Channel
from journalist.view_url import rule_to_query_string


@dataclass(frozen=True)
class OpenChannel:
    """A channel's row clicked: its lines wanted."""
    channel_id: int


@dataclass(frozen=True)
class MoveChannel:
    """A channel's row dropped on another level's."""
    channel_id: int
    level_id: str


@dataclass(frozen=True)
class OpenNotes:
    """A channel's notes icon pressed."""
    channel_id: int


@dataclass(frozen=True)
class RestoreChannel:
    """An archived channel's restore pressed."""
    channel_id: int


def compose_channel_title(channel: Channel) -> str:
    """"3 | syncd"; a built-in one has no number."""
    return channel.title if channel.id in BUILT_IN_NAMES else f"{channel.id} | {channel.title}"


class ChannelNode(VDOM):
    """A channel's data; its number the badge."""

    def __init__(self, channel: Channel):
        super().__init__(b'<channel>')
        self.channel_id: int = channel.id
        self.is_archived: bool = channel.archived_us > 0
        self.title: str = channel.title
        if channel.id not in BUILT_IN_NAMES:
            self.tag.set_attrs(__badge=f"#{channel.id}")

    def tree_view(self, tree_grid: TreeGrid) -> dict[str, str]:
        view = {"type": "channel", "title": self.title}
        if self.channel_id not in BUILT_IN_NAMES and not self.is_archived:
            view["drag"] = "channel"
        return view


class LevelNode(VDOM):
    def __init__(self, level: Level):
        super().__init__(b'<level>')
        self.level_id: str = level.id
        self.title: str = level.title
        self.tag.set_attrs(__tone=level.color)

    def tree_view(self, tree_grid: TreeGrid) -> dict[str, str]:
        return {"type": "level", "title": self.title, "drop": "channel"}


class ArchiveNode(VDOM):
    def __init__(self):
        super().__init__(b'<archive>')

    def tree_view(self, tree_grid: TreeGrid) -> dict[str, str]:
        return {"type": "level", "title": "Archive"}


class ChannelRows(RowActions):
    """The grid's source tree, kept as the census counts it. Part of the page, posts as it."""

    COLUMNS = """
        <columns>
            <col name="new" unit="count" label="new" help="lines since you last had it open"/>
            <col name="day" unit="count" label="day" help="lines in the last 24 hours"/>
            <col name="total" unit="count" label="total" help="lines in the whole journal, every boot and machine"/>
            <col name="last" label="last" help="its last line"/>
            <col name="mark_sorted" label="mark_sorted" help="yes: its lines leave Unsorted"/>
            <col name="status" label="status" help="the most severe level in the last 24 hours, by the markers, else the priority; good: a good line after it"/>
            <col name="rules" label="rules" help="a line is in the channel when any of them matches"/>
        </columns>
        """

    def __init__(self, page: Component, thread: EventQueueThread, levels: tuple[Level, ...]):
        self.page: Component = page
        self.thread: EventQueueThread = thread
        self.levels: dict[str, Level] = {level.id: level for level in levels}
        self.level_nodes: dict[str, LevelNode] = {
            level.id: LevelNode(level)
            for level in levels
        }
        self.channel_nodes: dict[int, ChannelNode] = {
            channel.id: ChannelNode(channel)
            for channel in BUILT_IN_CHANNELS.values()
        }
        self.archive_node: ArchiveNode = ArchiveNode()
        self.note_counts: dict[int, int] = {}
        self.waiting_counts: dict[int, int] = {}
        self.expanded_levels: set[str] = set()  # each opened once, with its first channel
        self.root: VDOM = VDOM(b'<channels>', *self.channel_nodes.values(), *self.level_nodes.values(), self.archive_node)

    def clicked(self, source: VDOM) -> None:
        match source:
            case ChannelNode(channel_id=channel_id):
                self.thread.asap(self.page, OpenChannel(channel_id), self.page)
            case LevelNode() | ArchiveNode():
                pass  # an empty one: nothing below it to open
            case _:
                raise AssertionError(f"a click on {source!r}")

    def act(self, source: VDOM, column: str, action: str) -> None:
        raise AssertionError(f"cell action {action!r} on {column!r}: this grid offers none")

    def act_on_title(self, source: VDOM, action: str) -> None:
        match source, action:
            case ChannelNode(channel_id=channel_id), "notes":
                self.thread.asap(self.page, OpenNotes(channel_id), self.page)
            case ChannelNode(channel_id=channel_id), "restore":
                self.thread.asap(self.page, RestoreChannel(channel_id), self.page)
            case _:
                raise AssertionError(f"title action {action!r} on {source!r}")

    def offers(self, source: VDOM) -> list[CellAction | CellMenuItem | TitleAction]:
        match source:
            case ChannelNode(channel_id=channel_id, is_archived=is_archived):
                actions = []
                if is_archived:
                    actions.append(TitleAction("restore", "restore", "back to its level, counted on from where it was left"))
                if channel_id in self.waiting_counts:
                    actions.append(TitleAction("notes", "approval", f"waits for your approval: {self.waiting_counts[channel_id]}"))
                elif channel_id in self.note_counts:
                    actions.append(TitleAction("notes", "notes", f"notes: {self.note_counts[channel_id]}"))
                return actions
            case _:
                return []

    def apply_row_drop(self, source: VDOM, onto: VDOM) -> None:
        match source, onto:
            case ChannelNode(), LevelNode() if source.parent_vdom is onto:
                pass  # put back where it was
            case ChannelNode(channel_id=channel_id), LevelNode(level_id=level_id):
                self.thread.asap(self.page, MoveChannel(channel_id, level_id), self.page)
            case _:
                raise AssertionError(f"{source!r} dropped onto {onto!r}")

    def read_row_channel(self, row: TreeRow) -> int:
        """A channel's row shares its node's tag."""
        return next(
            channel_id
            for channel_id, node in self.channel_nodes.items()
            if node.tag is row.nested[0].tag
        )

    def find_channel_row(self, grid: TreeGrid, channel_id: int) -> VDOM:
        """The channel's row on screen, else the grid's first."""
        rows = grid.xpath('tree').nested
        tag = self.channel_nodes[channel_id].tag if channel_id in self.channel_nodes else None
        return next((row for row in rows if row.nested[0].tag is tag), rows[0])

    def open_archive(self, grid: TreeGrid, current: int) -> VDOM:
        """Its first channel's row; while it is empty the open channel's: a level's row takes no focus."""
        if not self.archive_node.nested:
            return self.find_channel_row(grid, current)
        tree = grid.xpath('tree')
        row = next(row for row in tree.nested if row.nested[0].tag is self.archive_node.tag)
        if row.tag.attr("expanded") == "0":
            grid.expand(self.archive_node)
        return tree.nested[tree.nested.index(row) + 1]

    def show_counts(self, grid: TreeGrid, counts: Counts, current: int, zone: str) -> None:
        """current: the channel the page has open."""
        self.note_counts, self.waiting_counts = counts.note_counts, counts.waiting_counts
        first_filled = self.place_channel_nodes(counts.channel_list)
        self.fill_level_node(self.archive_node, counts.archived)
        for channel in (*BUILT_IN_CHANNELS.values(), *counts.channel_list, *counts.archived):
            self.write_channel_figures(channel, counts, current, zone)
        grid.reconcile()
        for node in first_filled:
            grid.expand(node)

    def place_channel_nodes(self, channels: tuple[Channel, ...]) -> list[LevelNode]:
        """Each under the level it has now, by its title now. The levels that got their first channel."""
        first_filled = []
        for level_id, level_node in self.level_nodes.items():
            level_channels = [channel for channel in channels if channel.level == level_id]
            self.fill_level_node(level_node, level_channels)
            if level_node.nested and level_id not in self.expanded_levels:
                self.expanded_levels.add(level_id)
                first_filled.append(level_node)
        return first_filled

    def fill_level_node(self, level_node: LevelNode | ArchiveNode, channels: Sequence[Channel]) -> None:
        """These and no other. A channel archived or restored gets a node, so a row, anew: the page reads drag= once."""
        nodes = []
        for channel in channels:
            node = self.channel_nodes.get(channel.id)
            if node is None or node.is_archived != (channel.archived_us > 0):
                node = self.channel_nodes[channel.id] = ChannelNode(channel)
            node.title = channel.title
            nodes.append(node)
        if level_node.nested != nodes:
            level_node.remove_child(*level_node.nested)
            for node in nodes:
                if node.parent_vdom is not None:
                    node.parent_vdom.remove_child(node)
            level_node.append_child(*nodes)

    def write_channel_figures(self, channel: Channel, counts: Counts, current: int, zone: str) -> None:
        """Only what changed; a figure not known is no attribute, an empty cell. A built-in channel
        has no visit, so no new lines."""
        node = self.channel_nodes[channel.id]
        built_in = channel.id in BUILT_IN_NAMES
        attrs = {
            "new": "",
            "day": "",
            "total": "",
            "last": "",
            "status": "",
            "__tone": "",
            "mark_sorted": "" if built_in else "yes" if channel.mark_sorted else "no",
            "rules": unquote_plus(" OR ".join(map(rule_to_query_string, channel.rules))),
            "__chosen": "1" if channel.id == current else "",
        }
        if (count := counts.channels.get(channel.id)) is not None:
            new, day, total = count.list_figures()
            last = datetime.fromtimestamp(count.last_us / 1_000_000, ZoneInfo(zone)) if count.last_us else ""
            attrs |= {
                "new": "" if built_in or new == "counting" else str(new),
                "day": "" if day == "counting" else str(day),
                "total": str(total),
                "last": f"{last:%Y-%m-%d %H:%M:%S}" if last else "",
                "status": count.status,
                "__tone": count.status,
            }
        for key, value in attrs.items():
            before = node.tag.attr(key) or ""
            if value and value != before:
                node.tag.set_attrs(**{key: value})
            elif before and not value:
                node.tag.remove_attr(key)
