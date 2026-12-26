# SPDX-License-Identifier: AGPL-3.0-only
"""channel_squares.py — the channels as squares under their levels: the page's second dashboard.

| node                                   | what                                                          |
|----------------------------------------|---------------------------------------------------------------|
| <squares>                              | the built-in channels, then every level                       |
| <level title= color= open= count=      | a level, how many channels it has; open 0: folded             |
|   drop="channel">                      |                                                               |
| <channel title= status= current= new=  | a square; status: ChannelCount's; current: the page has it    |
|   day= total= hours= hour_levels=      | open; lines, "" not counted yet; built-in: no new=, drag=      |
|   drag="channel">                      |                                                               |
|   archived=                            | 1: in the Archive, the last section, there while it has any;  |
|                                        | no figures, no drag=                                          |
| <channel> <action name="menu" menu=    | [...]: opens that <context_menu> (MENUS) on the channel;      |
|   class= title=>                       | class with-notes: it has notes                                |
| <channel> <action name="notes"         | before it, a raised hand, while a note there waits for the    |
|   class="approval" title=>             | owner's approval: opens the notes                             |
| <channel> <action name="delete_now"    | in its place once delete was picked there: the press that     |
|   class="confirm" title=>              | deletes                                                       |

MENUS        the page's, a <pick> of one comes with the pressed <action>: channel_menu, archive_menu, built_in_menu.
hours        lines in each of the last 24 hours, the current one last, a space between.
hour_levels  what each of those hours was, a comma between: a bar's colour. status is the state now:
             the square's border and background.
ORDER  by level, then number: a square keeps its place while its figures change.
"""

from __future__ import annotations

from collections.abc import Sequence

from gannet.vdom.vdom import VDOM
from journalist.census import ChannelCount, Counts, StoreCount
from journalist.channel_grid import compose_channel_title
from journalist.channels import Level
from journalist.source import BUILT_IN_CHANNELS, BUILT_IN_NAMES, Channel


class ChannelSquare(VDOM):
    def __init__(self, channel: Channel):
        super().__init__(b'<channel title="" status="" current="0" day="" total="" hours="" hour_levels="" archived="0">')
        self.channel_id: int = channel.id
        self.is_archived: bool = channel.archived_us > 0
        self.actions: tuple[dict[str, str], ...] = ()  # each <action>'s attributes, as drawn
        if channel.id in BUILT_IN_NAMES:
            self.menu: str = "built_in_menu"
        elif self.is_archived:
            self.menu = "archive_menu"
            self.tag.set_attrs(archived="1")
        else:
            self.menu = "channel_menu"
            self.tag.set_attrs(drag="channel")
        self.show_channel(channel)
        self.show_menu_actions(0, 0)

    def on_focus(self) -> VDOM | None:
        """Under a folded level no square is on screen: its heading takes the focus."""
        level = self.parent_vdom
        return level if isinstance(level, LevelSection) and level.tag.attr("open") == "0" else None

    def show_channel(self, channel: Channel) -> None:
        self.write_attrs({"title": compose_channel_title(channel)})

    def write_attrs(self, attrs: dict[str, str]) -> None:
        """Only what changed is written."""
        for key, value in attrs.items():
            if self.tag.attr(key) != value:
                self.tag.write_attr(key, value)

    def show_figures(self, count: ChannelCount | StoreCount | None, current: bool) -> None:
        attrs = {"current": "1" if current else "0", "status": count.status if count is not None else ""}
        match count:
            case ChannelCount(total=total, new=new, day_lines=day_lines, day=day, hour_levels=hour_levels):
                attrs |= {
                    "new": str(new),
                    "day": str(day_lines),
                    "total": str(total),
                    "hours": " ".join(map(str, day)),
                    "hour_levels": ",".join(hour_levels),
                }
            case StoreCount(total=total):
                attrs |= {"new": "", "day": "", "total": str(total), "hours": "", "hour_levels": ""}
            case None:
                attrs |= {"new": "", "day": "", "total": "", "hours": "", "hour_levels": ""}
        if self.channel_id in BUILT_IN_NAMES:
            del attrs["new"]  # it keeps no visit
        self.write_attrs(attrs)

    def show_menu_actions(self, note_count: int, waiting_count: int) -> None:
        menu = {
            "name": "menu",
            "class": "dots with-notes" if note_count else "dots",
            "menu": self.menu,
            "title": f"notes: {note_count}",
        }
        if waiting_count:
            approval = {
                "name": "notes",
                "class": "approval",
                "title": f"waits for your approval: {waiting_count}",
            }
            self.show_actions(approval, menu)
        else:
            self.show_actions(menu)

    def show_delete_confirm(self) -> None:
        self.show_actions({
            "name": "delete_now",
            "class": "confirm",
            "title": "delete?",
        })

    def show_actions(self, *actions: dict[str, str]) -> None:
        """These and no other; the same ones stay: a menu may be open."""
        if actions == self.actions:
            return
        self.actions = actions
        self.remove_child(*self.nested)
        for attrs in actions:
            action = VDOM(b'<action>', parent=self)
            action.tag.set_attrs(**attrs)


class LevelSection(VDOM):
    def __init__(self, level: Level):
        super().__init__(b'<level title="" color="" open="1" count="0" drop="channel">')
        self.level_id: str = level.id
        self.tag.set_attrs(title=level.title, color=level.color)

    def place_squares(self, squares: list[ChannelSquare]) -> None:
        """These and no other, in this order; each leaves the level it was in."""
        self.remove_child(*self.nested)
        for square in squares:
            if square.parent_vdom is not None:
                square.parent_vdom.remove_child(square)
        self.append_child(*squares)

    def toggle_section(self) -> None:
        self.tag.write_attr("open", "0" if self.tag.attr("open") == "1" else "1")


class ChannelSquares(VDOM):
    def __init__(self, levels: tuple[Level, ...]):
        super().__init__(b'<squares name="squares">')
        self.squares: dict[int, ChannelSquare] = {
            channel.id: ChannelSquare(channel)
            for channel in BUILT_IN_CHANNELS.values()
        }
        self.sections: dict[str, LevelSection] = {
            level.id: LevelSection(level)
            for level in levels
        }
        self.archive: LevelSection = LevelSection(Level("", "Archive", "", 0))
        self.archive.tag.set_attrs(open="0")
        self.archive.tag.remove_attr("drop")
        for node in (*self.squares.values(), *self.sections.values(), self.archive):
            self.append_child(node)

    def show_counts(self, counts: Counts, current: int, delete_confirms: set[int]) -> None:
        """current: the channel the page has open. delete_confirms: those whose delete waits for its second press."""
        channels = (*BUILT_IN_CHANNELS.values(), *counts.channel_list, *counts.archived)
        for channel_id in self.squares.keys() - {channel.id for channel in channels}:
            del self.squares[channel_id]  # deleted
        for level_id, section in self.sections.items():
            level_channels = [channel for channel in counts.channel_list if channel.level == level_id]
            self.fill_section(section, level_channels)
        self.fill_section(self.archive, counts.archived)

        for channel_id, square in self.squares.items():
            square.show_figures(counts.channels.get(channel_id), channel_id == current)
            if channel_id in delete_confirms:
                square.show_delete_confirm()
            else:
                square.show_menu_actions(counts.note_counts.get(channel_id, 0), counts.waiting_counts.get(channel_id, 0))

    def fill_section(self, section: LevelSection, channels: Sequence[Channel]) -> None:
        """A channel archived or restored gets a square anew: the page reads drag= once."""
        squares = []
        for channel in channels:
            square = self.squares.get(channel.id)
            if square is None or square.is_archived != (channel.archived_us > 0):
                square = self.squares[channel.id] = ChannelSquare(channel)
            square.show_channel(channel)
            squares.append(square)
        if section.nested != squares:
            section.place_squares(squares)
        if section.tag.attr("count") != str(len(squares)):
            section.tag.write_attr("count", str(len(squares)))

    def open_archive(self) -> VDOM:
        """Its first square; its own heading while it is empty."""
        self.archive.tag.write_attr("open", "1")
        return self.archive.nested[0] if self.archive.nested else self.archive

    def find_focus_square(self, channel_id: int) -> ChannelSquare:
        """The channel's, else the first."""
        return self.squares.get(channel_id) or next(iter(self.squares.values()))
