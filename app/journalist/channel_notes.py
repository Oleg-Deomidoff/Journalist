# SPDX-License-Identifier: AGPL-3.0-only
"""channel_notes.py — a channel's notes in the page.

| node               | what                                                          |
|--------------------|---------------------------------------------------------------|
| <notes title=>     | the window; title: the channel's                              |
| <action name=      | copies href=, the notes as text, whole address, in the page:  |
|   "copy_url" href=> | no click comes here                                           |
| <close>            | its x                                                         |
| <note title= ts=   | a note, the newest first; ts: its last writing, µs; its VTEXT |
|   user= host= ip=  | the body. The rest: who wrote it and from where, "" when not  |
|   model= session=  | recorded; state: one of NOTE_STATES                           |
|   state=>          |                                                               |
| <note> <opt title= | a choice it offered, on="1" the one the owner took; not under |
|   on=>             | the note with the form: there they are buttons                |
| <panel             | while a note waits: under that note, the first there          |
|   class="Form"     |                                                               |
|   name="approval"> |                                                               |
| … <editor          | the owner's comment                                           |
|   id="approval_    |                                                               |
|   comment">        |                                                               |
| … <action name=    | 1, 2 …: a choice of the note, title: the agent's text;        |
|   title=>          | send_back, which needs the comment                            |

ONE FORM  the oldest note that waits has it, and a decision closes the window: a double click decides once.
"""

from __future__ import annotations

from gannet.vdom.text_editor import editor
from gannet.vdom.vdom import VDOM, VTEXT
from journalist.channels import ChannelNote, NoteChoice
from journalist.source import compose_channel_name


class NotesWindow(VDOM):
    """Built at each opening."""

    def __init__(self, channel_id: int, title: str, notes: list[ChannelNote]):
        super().__init__(b'<notes name="notes" title="">')
        self.channel_id: int = channel_id
        self.comment: str = ""
        self.tag.set_attrs(title=title)
        copy = VDOM(b'<action name="copy_url" title="copy text url">', parent=self)
        copy.tag.set_attrs(href=f"channel/{compose_channel_name(channel_id)}/notes")
        self.close: VDOM = VDOM(b'<close name="close" title="close (Esc)">', parent=self)
        self.waiting: list[ChannelNote] = [note for note in reversed(notes) if note.state == "waiting"]
        for note in self.waiting[:1]:
            self.add_note(note)
            self.add_approval_form(note)
        for note in notes:
            if note not in self.waiting[:1]:
                self.add_choices(self.add_note(note), note.choices)

    @staticmethod
    def add_choices(node: VDOM, choices: tuple[NoteChoice, ...]) -> None:
        for choice in choices:
            opt = VDOM(b'<opt title="" on="0">', parent=node)
            opt.tag.set_attrs(title=f"{choice.position}. {choice.title}", on="1" if choice.pick_us else "0")

    def add_note(self, note: ChannelNote) -> VDOM:
        node = VDOM(b'<note title="" ts="">', VTEXT(note.body), parent=self)
        node.tag.set_attrs(
            title=note.title,
            ts=str(note.time_us),
            user=note.user,
            host=note.host,
            ip=note.ip,
            model=note.model,
            session=note.session,
            state=note.state
        )
        return node

    def add_approval_form(self, note: ChannelNote) -> None:
        panel = VDOM(b'<panel class="Form" name="approval">', parent=self)
        more = f" {len(self.waiting) - 1} more on this channel after it." if len(self.waiting) > 1 else ""
        lead = f"Note {note.id} waits for your approval: pick one, the first is what the agent recommends. The comment goes with it.{more}"
        VDOM(b'<label name="approval_lead">', VTEXT(lead), parent=panel)
        editor(panel, "approval_comment", "textarea", "")
        for choice in note.choices:
            action = VDOM(b'<action class="choice">', parent=panel)
            action.tag.set_attrs(name=str(choice.position), title=choice.title)
        panel.add_fragment(b'<action name="send_back" class="send-back" title="Send back with the comment"/>')
