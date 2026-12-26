# SPDX-License-Identifier: AGPL-3.0-only
"""notes_md.py — a channel's notes for a program: read, posted, changed, deleted.

| method | path                         | meaning                                  |
|--------|------------------------------|------------------------------------------|
| GET    | /channel/<channel>/notes     | every note, the newest first             |
| GET    | /channel/<channel>/note/<id> | one                                      |
| POST   | /channel/<channel>/note      | title=, body=, state=, WRITER: a new one |
| POST   | /channel/<channel>/note/<id> | the same: written anew, time and writer  |
| DELETE | /channel/<channel>/note/<id> | ?WRITER: gone from the notes             |
| POST   | …/note/<id>/state            | state=, WRITER: its state alone          |
| GET    | /channel/<channel>/history   | every writing, a deleted note's too      |

<channel>: a number, or all, default, unsorted.
CHOICES: with state=waiting choice= 1 to 5 times; with state=approved position=, the one taken.
WRITER: user=, host=, model=, session=, each required; the ip is the server's to see.
"""

from __future__ import annotations

from typing import Mapping, Sequence

from gannet.websocket.file_reply import PageRequest
from journalist.channels import ChannelNote, NoteWriter, NoteWriting
from journalist.source import BUILT_IN_CHANNELS, Channel, compose_channel_name, read_channel_id
from journalist.view_url import format_time, read_single_param


WRITER_PARAMS = frozenset({"user", "host", "model", "session"})


def read_note_channel(name: str) -> int:
    if name not in BUILT_IN_CHANNELS and not name.isdecimal():
        raise ValueError(f"channel {name!r} is not a number, nor one of {', '.join(BUILT_IN_CHANNELS)}")
    return read_channel_id(name)


def read_note_number(text: str) -> int:
    if not text.isdecimal():
        raise ValueError(f"note {text!r} is not a note's number")
    return int(text)


def read_note_text(params: Mapping[str, Sequence[str]]) -> tuple[str, str]:
    """A POST's title and body."""
    if unknown := set(params) - WRITER_PARAMS - {"title", "body", "choice"}:
        raise ValueError(f"note: unknown params {sorted(unknown)}")
    return read_single_param(params, "title", ""), read_single_param(params, "body", "")


def read_note_state(params: Mapping[str, Sequence[str]]) -> str:
    """A state POST's: state= is required, empty makes it a plain note."""
    if unknown := set(params) - WRITER_PARAMS - {"state", "choice", "position"}:
        raise ValueError(f"note state: unknown params {sorted(unknown)}")
    if "state" not in params:
        raise ValueError("note state: state= is missing")
    return read_single_param(params, "state", "")


def read_choice_position(params: Mapping[str, Sequence[str]]) -> int:
    position = read_single_param(params, "position", "")
    if not position.isdecimal():
        raise ValueError(f"note position {position!r}: state=approved takes position=, the number of the choice the owner took")
    return int(position)


def read_note_writer(request: PageRequest, params: Mapping[str, Sequence[str]]) -> NoteWriter:
    """ip: behind a proxy the client it names, else the connection's own."""
    forwarded = request.headers.get("x-forwarded-for", request.peer)
    return NoteWriter(
        user=read_single_param(params, "user", ""),
        host=read_single_param(params, "host", ""),
        model=read_single_param(params, "model", ""),
        session=read_single_param(params, "session", ""),
        ip=forwarded.split(",")[0].strip(),
    )


def list_note_titles(base: str, channel: Channel, notes: list[ChannelNote]) -> list[str]:
    """Above a view's lines; nothing for a channel with no note."""
    if not notes:
        return []
    return [
        f"Notes on this channel, the newest first, whole at {base}/channel/{compose_channel_name(channel.id)}/notes :",
        "",
        *(
            f"- {note.id}, {format_time(note.time_us)}: {note.title}{compose_note_state(note)}"
            for note in notes
        ),
        "",
    ]


def compose_note_state(note: ChannelNote | NoteWriting) -> str:
    """After its title; "" for a plain note."""
    return f" [{note.state}]" if note.state else ""


def list_note_choices(note: ChannelNote | NoteWriting) -> list[str]:
    """Under its text; nothing for a note that never waited."""
    if not note.choices:
        return []
    return [
        "",
        "Choices for the owner:",
        "",
        *(
            f"{choice.position}. {choice.title}{' [chosen by the owner]' if choice.pick_us else ''}"
            for choice in note.choices
        ),
        "",
    ]


def compose_note_origin(note: ChannelNote | NoteWriting) -> str:
    if not note.user:
        return "writer not recorded"
    return f"user {note.user}, host {note.host}, ip {note.ip}, model {note.model}, session {note.session}"


def render_notes(base: str, channel: Channel, notes: list[ChannelNote]) -> str:
    """base: the server's address."""
    name = compose_channel_name(channel.id)
    texts = [
        f"## Note {note.id}: {note.title}{compose_note_state(note)}\n\n{format_time(note.time_us)}, {compose_note_origin(note)}\n\n{note.body}\n" + "\n".join(list_note_choices(note))
        for note in notes
    ]
    return "\n".join([
        f"# Notes on channel {name}: {channel.title}",
        "",
        f"Its lines: {base}/view.md?channel={name} . All its notes: {base}/channel/{name}/notes . Every writing of them: {base}/channel/{name}/history . "
        f"How to write one, and the user=, host=, model=, session= each write must give: {base}/view.md?open=manual",
        "",
        *(texts or ["No notes.", ""]),
    ])


def render_note_history(base: str, channel: Channel, writings: list[NoteWriting]) -> str:
    """base: the server's address."""
    name = compose_channel_name(channel.id)
    texts = [
        f"## Note {writing.note}, {writing.action}: {writing.title}{compose_note_state(writing)}\n\n{format_time(writing.time_us)}, {compose_note_origin(writing)}\n\n{writing.body}\n" + "\n".join(list_note_choices(writing))
        for writing in writings
    ]
    return "\n".join([
        f"# History of the notes on channel {name}: {channel.title}",
        "",
        "Every create, update, state change and delete, the newest first, each with its writer and the choices it offered or the owner took. A delete shows the text it dropped; "
        "a snapshot is a note from before the history was kept, as it was then.",
        f"The notes as they are now: {base}/channel/{name}/notes",
        "",
        *(texts or ["No writings.", ""]),
    ])
