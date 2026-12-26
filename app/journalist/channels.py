# SPDX-License-Identifier: AGPL-3.0-only
"""channels.py — channels.db3: the levels, the channels and their rules.

LEVEL    a channel's importance, one ordered list (rank): the owner's. Named in code: noise, whose
         sorted lines the Default channel hides. Not a line's priority (prio=).
CHANNEL  a saved view: its settings (boot, since, columns), a level, a title; checked: the owner
         has looked at it. visit_us: when the owner last had it open in a page.
         mark_sorted: 1, its lines leave Unsorted; 0, a new channel's: it only observes them.
RULE     the view params that filter (RULE_PARAMS), kept as a query string: what a URL shows is
         what its rule keeps. A line is in the channel when any rule matches it.
LINES    which lines a channel has, by the journal's own numbers (channel_lines.py): written by
         the census, whole: 0 until it has read the journal by the rules the channel has now.
         A change of how a rule matches is a step in ChannelsTable.versions that sets whole = 0,
         in journal_files too.
FILES    what each journal file's lines count to (journal_files, file_*): written by the census, read
         at its start, so that only the lines after line_last are counted.
MARKER   the level a line counts as in the channel's status.
MADE     by make install (this module run), never at a first use.
STATE    a Fix note's; that it is fixed the status says. A changed text waits again.
CHOICE   an action the owner may pick on a note that waits, the agent's: the first is what it recommends.
DECISION the owner's, from the page: the choice taken or the note sent back, a note of its own too.
PRESET   Poor Logging: there at every start of the app.
ARCHIVED a channel no line is matched against. Its ranges and its share of the files' counts stay as they
         were; whole: 1 while they are usable. Restored, it is counted on from the archive's time: the
         files with a later line are read anew, no other. The time goes back when an older file is
         counted without it (store_file_count). A line another machine sends after the archive
         with a time before it is not looked for.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import Counter
from dataclasses import dataclass, replace
from itertools import groupby
from typing import ClassVar, Iterable, TypedDict

from systemd import journal

from gannet.db.db import DB, DatabaseDamaged, ReadConnection, Table, WriteConnection
from journalist.channel_lines import ChannelSnapshot, ChannelTallies, LineRanges, LinesSnapshot, ScopeMatcher, SequenceRanges, Signals, list_count_terms, read_line_number
from journalist.line_tally import LineScope, ScopeTallies
from journalist.load import FieldTally, FileCount, FileKey, GoneFiles, list_journal_files
from journalist.ram_index import RAM_CHOICE_PATH
from journalist.source import ALL_LINES, BUILT_IN_NAMES, NOISE_LEVEL, Channel, Marker, Rule, compose_built_in_channel, compose_channel_name, list_hiding_channels
from journalist.view_url import parse_columns, parse_time, rule_from_query_string, rule_to_query_string


class NoSuchChannel(ValueError):
    """channel= names none."""


class NoSuchNote(ValueError):
    """The channel has no such note."""


NOTE_STATES = {
    "": "a plain note",
    "waiting": "a fix that waits for the owner's approval",
    "approved": "a fix the owner approved, as the note's text is now",
    "revise": "the owner sent it back with a comment: rewrite the note by it, then it waits again",
    "blocked": "a fix no agent may do: the text says who has to act",
}


class LevelsTable(Table):
    table_name = "levels"
    current_definition = """
    CREATE TABLE levels (
        id    TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        color TEXT NOT NULL,
        rank  INTEGER NOT NULL
    );
    """


class ChannelsTable(Table):
    """boot, since, columns: as boot=, since=, cols=; "-24h" stays relative. archived: when, µs; 0: active."""
    table_name = "channels"
    current_definition = """
    CREATE TABLE channels (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        title   TEXT NOT NULL,
        level   TEXT NOT NULL,
        checked INTEGER NOT NULL,
        boot    TEXT NOT NULL,
        since   TEXT NOT NULL,
        columns TEXT NOT NULL,
        visit_us INTEGER NOT NULL DEFAULT 0,
        mark_sorted INTEGER NOT NULL DEFAULT 0,
        whole INTEGER NOT NULL DEFAULT 0,
        last_us INTEGER NOT NULL DEFAULT 0,
        archived INTEGER NOT NULL DEFAULT 0
    );
    """
    versions = [
        "ALTER TABLE channels ADD COLUMN visit_us INTEGER NOT NULL DEFAULT 0;",
        "ALTER TABLE channels ADD COLUMN mark_sorted INTEGER NOT NULL DEFAULT 0;",
        """
        ALTER TABLE channels ADD COLUMN whole INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE channels ADD COLUMN last_us INTEGER NOT NULL DEFAULT 0;
        """,
        "ALTER TABLE channels ADD COLUMN archived INTEGER NOT NULL DEFAULT 0;",
    ]


class RulesTable(Table):
    table_name = "rules"
    current_definition = """
    CREATE TABLE rules (
        id      INTEGER PRIMARY KEY,
        channel INTEGER NOT NULL,
        params  TEXT NOT NULL
    );
    CREATE INDEX rules_channel ON rules (channel);
    """


class SequencesTable(Table):
    """The journal's sequences a line number counts in: seqnum_id a cursor's s=."""
    table_name = "sequences"
    current_definition = """
    CREATE TABLE sequences (
        id        INTEGER PRIMARY KEY,
        seqnum_id TEXT NOT NULL UNIQUE
    );
    """


class ChannelLinesTable(Table):
    """Lines line_start..line_end, no number missing. channel 0: every line checked. A channel's
    ranges never overlap, two channels' may."""
    table_name = "channel_lines"
    current_definition = """
    CREATE TABLE channel_lines (
        channel    INTEGER NOT NULL,
        sequence   INTEGER NOT NULL,
        line_start INTEGER NOT NULL,
        line_end   INTEGER NOT NULL,
        PRIMARY KEY (channel, sequence, line_start)
    ) WITHOUT ROWID;
    """


class MarkersTable(Table):
    """level: one of MARKER_LEVELS. In the owner's order, by id."""
    table_name = "markers"
    current_definition = """
    CREATE TABLE markers (
        id      INTEGER PRIMARY KEY,
        channel INTEGER NOT NULL,
        level   TEXT NOT NULL,
        params  TEXT NOT NULL
    );
    CREATE INDEX markers_channel ON markers (channel);
    """


class NotesTable(Table):
    """channel: a built-in one's too. time_us, user .. ip: the text's last writing; user "": writer not
    recorded. state: one of NOTE_STATES, since state_us."""
    table_name = "notes"
    current_definition = """
    CREATE TABLE notes (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        channel INTEGER NOT NULL,
        time_us INTEGER NOT NULL,
        title   TEXT NOT NULL,
        body    TEXT NOT NULL,
        user    TEXT NOT NULL DEFAULT '',
        host    TEXT NOT NULL DEFAULT '',
        model   TEXT NOT NULL DEFAULT '',
        session TEXT NOT NULL DEFAULT '',
        ip      TEXT NOT NULL DEFAULT '',
        state   TEXT NOT NULL DEFAULT '',
        state_us INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX notes_channel ON notes (channel);
    """
    versions = [
        """
        ALTER TABLE notes ADD COLUMN user TEXT NOT NULL DEFAULT '';
        ALTER TABLE notes ADD COLUMN host TEXT NOT NULL DEFAULT '';
        ALTER TABLE notes ADD COLUMN model TEXT NOT NULL DEFAULT '';
        ALTER TABLE notes ADD COLUMN session TEXT NOT NULL DEFAULT '';
        ALTER TABLE notes ADD COLUMN ip TEXT NOT NULL DEFAULT '';
        """,
        """
        INSERT INTO note_writings (note, channel, action, time_us, title, body, user, host, model, session, ip)
        SELECT id, channel, 'snapshot', time_us, title, body, user, host, model, session, ip
          FROM notes
         ORDER BY time_us, id;
        """,
        """
        ALTER TABLE notes ADD COLUMN state TEXT NOT NULL DEFAULT '';
        ALTER TABLE notes ADD COLUMN state_us INTEGER NOT NULL DEFAULT 0;
        """,
        """
        INSERT INTO note_choices (note, writing_us, position, title)
        SELECT id, state_us, 1, 'Approve'
          FROM notes
         WHERE state = 'waiting';
        """,
    ]


class NoteChoicesTable(Table):
    """Rows are only added: a choice stays when its note is rewritten or deleted.

    | writing_us | time_us of the note's writing that offered it |
    | position   | from 1, the agent's order                     |
    | pick_us    | the owner took it then; 0: not                |
    """
    table_name = "note_choices"
    current_definition = """
    CREATE TABLE note_choices (
        note       INTEGER NOT NULL,
        writing_us INTEGER NOT NULL,
        position   INTEGER NOT NULL,
        title      TEXT NOT NULL,
        pick_us    INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (note, writing_us, position)
    ) WITHOUT ROWID;
    """
    versions = [
        """
        ALTER TABLE note_choices RENAME TO note_choices_v0;
        CREATE TABLE note_choices (
            note       INTEGER NOT NULL,
            writing_us INTEGER NOT NULL,
            position   INTEGER NOT NULL,
            title      TEXT NOT NULL,
            pick_us    INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (note, writing_us, position)
        ) WITHOUT ROWID;
        INSERT INTO note_choices (note, writing_us, position, title, pick_us)
        SELECT note,
               (SELECT max(time_us) FROM note_writings WHERE note = note_choices_v0.note AND state = 'waiting'),
               position,
               title,
               pick_us
          FROM note_choices_v0;
        DROP TABLE note_choices_v0;
        """,
    ]


class NoteWritingsTable(Table):
    """Rows are only added.

    | action   | title, body                                    |
    |----------|------------------------------------------------|
    | create   | as written                                     |
    | update   | as written                                     |
    | delete   | what it dropped                                |
    | snapshot | the note as it was when the history began      |
    | state    | the note's, its state now another              |
    """
    table_name = "note_writings"
    current_definition = """
    CREATE TABLE note_writings (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        note    INTEGER NOT NULL,
        channel INTEGER NOT NULL,
        action  TEXT NOT NULL,
        time_us INTEGER NOT NULL,
        title   TEXT NOT NULL,
        body    TEXT NOT NULL,
        user    TEXT NOT NULL,
        host    TEXT NOT NULL,
        model   TEXT NOT NULL,
        session TEXT NOT NULL,
        ip      TEXT NOT NULL,
        state   TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX note_writings_channel ON note_writings (channel);
    """
    versions = [
        "ALTER TABLE note_writings ADD COLUMN state TEXT NOT NULL DEFAULT '';",
    ]


class WorkflowTemplatesTable(Table):
    """The newest is in use; body '': the default."""
    table_name = "workflow_templates"
    current_definition = """
    CREATE TABLE workflow_templates (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        title   TEXT NOT NULL,
        body    TEXT NOT NULL,
        time_us INTEGER NOT NULL
    );
    """


class WorkflowPrefixesTable(Table):
    """The newest is in use; a text '': its default."""
    table_name = "workflow_prefixes"
    current_definition = """
    CREATE TABLE workflow_prefixes (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        proactive TEXT NOT NULL,
        asking    TEXT NOT NULL,
        active    TEXT NOT NULL,
        time_us   INTEGER NOT NULL
    );
    """


class JournalFilesTable(Table):
    """A journal file, by its first line; its lines up to line_last are in the file_ tables.
    whole: 0 until channel_lines has them too, and again once a channel is counted otherwise: such a
    file is read anew."""
    table_name = "journal_files"
    current_definition = """
    CREATE TABLE journal_files (
        id         INTEGER PRIMARY KEY,
        sequence   INTEGER NOT NULL,
        line_first INTEGER NOT NULL,
        line_last  INTEGER NOT NULL,
        whole      INTEGER NOT NULL DEFAULT 0,
        UNIQUE (sequence, line_first)
    );
    """


class LineScopesTable(Table):
    """A LineScope: a row per channel in it, with the priority its lines have there."""
    table_name = "line_scopes"
    current_definition = """
    CREATE TABLE line_scopes (
        scope    INTEGER NOT NULL,
        channel  INTEGER NOT NULL,
        priority INTEGER NOT NULL,
        PRIMARY KEY (scope, channel)
    ) WITHOUT ROWID;
    """


class FileTalliesTable(Table):
    """field '': every line once."""
    table_name = "file_tallies"
    current_definition = """
    CREATE TABLE file_tallies (
        file     INTEGER NOT NULL,
        scope    INTEGER NOT NULL,
        boot     TEXT NOT NULL,
        priority INTEGER NOT NULL,
        field    TEXT NOT NULL,
        value    TEXT NOT NULL,
        lines    INTEGER NOT NULL,
        PRIMARY KEY (file, scope, boot, priority, field, value)
    ) WITHOUT ROWID;
    """


class FileMinutesTable(Table):
    table_name = "file_minutes"
    current_definition = """
    CREATE TABLE file_minutes (
        file     INTEGER NOT NULL,
        scope    INTEGER NOT NULL,
        boot     TEXT NOT NULL,
        priority INTEGER NOT NULL,
        minute   INTEGER NOT NULL,
        lines    INTEGER NOT NULL,
        PRIMARY KEY (file, scope, boot, priority, minute)
    ) WITHOUT ROWID;
    """


class FileFieldsTable(Table):
    """The journal fields' names, each with a value it had."""
    table_name = "file_fields"
    current_definition = """
    CREATE TABLE file_fields (
        file    INTEGER NOT NULL,
        name    TEXT NOT NULL,
        lines   INTEGER NOT NULL,
        example TEXT NOT NULL,
        PRIMARY KEY (file, name)
    ) WITHOUT ROWID;
    """


class FileSignalsTable(Table):
    """The newest line, us, of a channel's level in an hour: of the day before the file was read."""
    table_name = "file_signals"
    current_definition = """
    CREATE TABLE file_signals (
        file    INTEGER NOT NULL,
        channel INTEGER NOT NULL,
        hour    INTEGER NOT NULL,
        level   TEXT NOT NULL,
        last_us INTEGER NOT NULL,
        PRIMARY KEY (file, channel, hour, level)
    ) WITHOUT ROWID;
    """


class ChannelsTables(TypedDict):
    levels: LevelsTable
    channels: ChannelsTable
    rules: RulesTable
    sequences: SequencesTable
    channel_lines: ChannelLinesTable
    notes: NotesTable
    note_writings: NoteWritingsTable
    note_choices: NoteChoicesTable
    markers: MarkersTable
    workflow_templates: WorkflowTemplatesTable
    workflow_prefixes: WorkflowPrefixesTable
    journal_files: JournalFilesTable
    line_scopes: LineScopesTable
    file_tallies: FileTalliesTable
    file_minutes: FileMinutesTable
    file_fields: FileFieldsTable
    file_signals: FileSignalsTable


@dataclass(frozen=True)
class Level:
    id: str
    title: str
    color: str
    rank: int


@dataclass(frozen=True)
class ChannelSettings:
    """What a channel is besides its rules: a POST's, or the edit window's."""
    title: str
    level: str
    boot: str
    since: str
    columns: str
    mark_sorted: str = "no"


@dataclass(frozen=True)
class ChannelRow:
    id: int
    title: str
    level: str
    checked: int
    boot: str
    since: str
    columns: str
    visit_us: int
    mark_sorted: int
    archived: int

    SELECT_COLUMNS: ClassVar[str] = """
        id,
        title,
        level,
        checked,
        boot,
        since,
        columns,
        visit_us,
        mark_sorted,
        archived
    """


@dataclass(frozen=True)
class WorkflowTemplate:
    title: str
    body: str

    DEFAULT_TITLE: ClassVar[str] = "Default Template"
    SELECT_COLUMNS: ClassVar[str] = """
        title,
        body
    """


@dataclass(frozen=True)
class WorkflowPrefixes:
    """The two modes of an agent, one of them active: its text stands above the template's."""
    proactive: str
    asking: str
    active: str

    TITLES: ClassVar[dict[str, str]] = {
        "proactive": "Proactive",
        "asking": "Asks first",
    }
    SELECT_COLUMNS: ClassVar[str] = """
        proactive,
        asking,
        active
    """


@dataclass(frozen=True)
class NoteWriter:
    """As it names itself, a person's model human; ip as the server saw it."""
    user: str
    host: str
    model: str
    session: str
    ip: str


@dataclass(frozen=True)
class NoteChoice:
    note: int
    writing_us: int
    position: int
    title: str
    pick_us: int = 0

    CHOICES_MAX: ClassVar[int] = 5
    TITLE_MAX: ClassVar[int] = 100
    SELECT_COLUMNS: ClassVar[str] = """
        note,
        writing_us,
        position,
        title,
        pick_us
    """


@dataclass(frozen=True)
class NoteRow:
    id: int
    time_us: int
    title: str
    body: str
    user: str
    host: str
    model: str
    session: str
    ip: str
    state: str = ""
    state_us: int = 0

    SELECT_COLUMNS: ClassVar[str] = """
        id,
        time_us,
        title,
        body,
        user,
        host,
        model,
        session,
        ip,
        state,
        state_us
    """


@dataclass(frozen=True)
class ChannelNote(NoteRow):
    """choices: the last it offered, also once the owner took one."""
    choices: tuple[NoteChoice, ...] = ()


@dataclass(frozen=True)
class FixNoteRow:
    channel: int
    id: int
    time_us: int
    title: str
    body: str
    state: str
    state_us: int

    SELECT_COLUMNS: ClassVar[str] = """
        channel,
        id,
        time_us,
        title,
        body,
        state,
        state_us
    """


@dataclass(frozen=True)
class FixNote(FixNoteRow):
    """A note that has a state."""
    choices: tuple[NoteChoice, ...] = ()


@dataclass(frozen=True)
class NoteWritingRow:
    note: int
    action: str
    time_us: int
    title: str
    body: str
    user: str
    host: str
    model: str
    session: str
    ip: str
    state: str = ""

    SELECT_COLUMNS: ClassVar[str] = """
        note,
        action,
        time_us,
        title,
        body,
        user,
        host,
        model,
        session,
        ip,
        state
    """


@dataclass(frozen=True)
class NoteWriting(NoteWritingRow):
    """choices: those it offered; an approval's, the one taken."""
    choices: tuple[NoteChoice, ...] = ()


@dataclass(frozen=True)
class NearLine:
    """A line on, or back, from a cursor; cursor "": none."""
    cursor: str
    us: int


NO_LINE = NearLine("", 0)


class LineJumps:
    """A channel's next and previous line by the ranges, no rule run: for one thread. A line past
    the ranges is not checked yet, so it is a candidate too.

    NUMBERS  a sequence's place is found by the line's cursor, its lines by their numbers: never by
             time, which steps back in a receiver's sequence of several machines.
    PENDING  a sequence's nearest line, until the reader is past it.
    """

    def __init__(self, db: ChannelsDBReading, channel: Channel, sorting: tuple[int, ...]):
        """sorting: the channels whose lines a built-in one leaves out."""
        self.db: ChannelsDBReading = db
        self.channel_id: int = ALL_LINES if channel.id in BUILT_IN_NAMES else channel.id
        self.sorting: tuple[int, ...] = sorting
        self.sequences: dict[str, int] = {}
        self.files: list[str] = []
        self.readers: dict[str, journal.Reader] = {}
        self.pending: dict[tuple[bool, str], tuple[int, NearLine]] = {}  # its number, 0: none

    def follow_store(self) -> bool:
        """Before each window: files rotated or dropped since are opened anew. False: a channel it
        needs is not whole, its rules changed: the ranges find nothing now."""
        needs = set(self.sorting) if self.channel_id == ALL_LINES else {self.channel_id}
        if not needs <= self.db.list_whole_channels() or not self.db.has_checked_lines():
            return False
        self.sequences = dict(self.db.execute("SELECT seqnum_id, id FROM sequences"))
        if (files := list_journal_files()) != self.files:
            self.close_readers()
            self.files, self.readers = files, open_sequence_readers(files)
        return True

    def close_readers(self) -> None:
        for reader in self.readers.values():
            reader.close()

    def close(self) -> None:
        """The connection by its `with` exit: that ends its use of the file, a bare close() does not."""
        self.close_readers()
        self.db.__exit__(None, None, None)

    def find_next_line(self, cursor: str) -> tuple[str, int]:
        return self.find_near_line(cursor, True)

    def find_previous_line(self, cursor: str) -> tuple[str, int]:
        return self.find_near_line(cursor, False)

    def find_near_line(self, cursor: str, forward: bool) -> tuple[str, int]:
        """The nearest in time of the sequences' own nearest."""
        near = [
            line
            for sequence in self.readers
            if (line := self.find_sequence_line(sequence, cursor, forward)).cursor
        ]
        if not near:
            return "", 0
        nearest = (min if forward else max)(near, key=lambda line: line.us)
        return nearest.cursor, nearest.us

    def find_sequence_line(self, sequence: str, cursor: str, forward: bool) -> NearLine:
        reader = self.readers[sequence]
        own, number = read_line_number(cursor)
        if own != sequence:
            reader.seek_cursor(cursor)
            has_line = reader._next()
            if not forward:  # stepped back from the line past it: right after a seek it lands in another file
                if not has_line:
                    reader.seek_tail()
                has_line = reader._previous()
            if not has_line:
                return NO_LINE
            _, number = read_line_number(reader._get_cursor())
        else:
            number += 1 if forward else -1

        near, line = self.pending.get((forward, sequence), (0, NO_LINE))
        if near and self.find_number(sequence, number, forward) == near:
            return line
        while number := self.find_number(sequence, number, forward):
            reader.seek_cursor(f"s={sequence};i={number:x}")
            has_line = reader._next()
            _, landed = read_line_number(reader._get_cursor()) if has_line else ("", 0)
            if has_line and (landed == number or (forward and number > self.read_last_number(sequence))):
                line = NearLine(reader._get_cursor(), reader._get_realtime())
                self.pending[forward, sequence] = landed, line
                return line
            # dropped by the journal: on from the nearest line it holds
            if not forward:
                if not has_line:
                    reader.seek_tail()
                has_line = reader._previous()
                _, landed = read_line_number(reader._get_cursor()) if has_line else ("", 0)
            if not has_line:
                break
            number = landed
        return NO_LINE

    def read_last_number(self, sequence: str) -> int:
        row = self.db.execute("""
            SELECT max(line_end)
              FROM channel_lines
             WHERE channel = 0 AND sequence = ?
            """, (self.sequences.get(sequence, 0),)).fetchone()
        return row[0] or 0

    def find_number(self, sequence: str, number: int, forward: bool) -> int:
        """The nearest candidate from the number on, itself included; 0: none."""
        last = self.read_last_number(sequence)
        while number > 0:
            if number > last:
                return number  # not checked yet
            start, end = self.find_range(self.channel_id, sequence, number, forward)
            if not end:
                return last + 1 if forward else 0
            number = max(number, start) if forward else min(number, end)

            past = self.find_sorted_end(sequence, number, forward)
            if not past:
                return number
            number = past + 1 if forward else past - 1
        return 0

    def find_sorted_end(self, sequence: str, number: int, forward: bool) -> int:
        """The far end of a sorting channel's range that holds the number; 0: none does."""
        for channel_id in self.sorting:
            start, end = self.find_range(channel_id, sequence, number, False)
            if start <= number <= end:
                return end if forward else start
        return 0

    def find_range(self, channel_id: int, sequence: str, number: int, forward: bool) -> tuple[int, int]:
        """The range that holds the number, else the next one, or the one before; (0, 0): none."""
        place = (channel_id, self.sequences.get(sequence, 0), number)
        before = self.db.execute("""
            SELECT line_start, line_end
              FROM channel_lines
             WHERE channel = ? AND sequence = ? AND line_start <= ?
             ORDER BY line_start DESC
             LIMIT 1
            """, place).fetchone() or (0, 0)
        if not forward or before[1] >= number:
            return before
        return self.db.execute("""
            SELECT line_start, line_end
              FROM channel_lines
             WHERE channel = ? AND sequence = ? AND line_start > ?
             ORDER BY line_start
             LIMIT 1
            """, place).fetchone() or (0, 0)


def open_sequence_readers(files: list[str]) -> dict[str, journal.Reader]:
    """A Reader per sequence, on its files; a file is of one."""
    by_sequence: dict[str, list[str]] = {}
    for path in files:
        try:
            reader = journal.Reader(files=[path])
        except OSError:
            continue  # corrupted, or dropped since the listing: the plain Reader skips it too
        try:
            reader.seek_head()
            if reader._next():
                sequence, _ = read_line_number(reader._get_cursor())
                by_sequence.setdefault(sequence, []).append(path)
        finally:
            reader.close()
    return {
        sequence: journal.Reader(files=paths)
        for sequence, paths in by_sequence.items()
    }


class ChannelsDBReading(ReadConnection):
    def read_levels(self) -> list[Level]:
        return self.select_rows(Level, "SELECT id, title, color, rank FROM levels ORDER BY rank")

    def read_channel(self, channel_id: int) -> Channel:
        """A number's, an archived one's too, or a built-in one."""
        channels = self.read_channels()
        if channel_id in BUILT_IN_NAMES:
            return compose_built_in_channel(channel_id, channels)
        archived = self.read_archived_channels()
        for channel in (*channels, *archived):
            if channel.id == channel_id:
                return channel
        raise NoSuchChannel(f"journal URL: no channel {channel_id}")

    def has_channel_title(self, title: str) -> bool:
        return self.execute("SELECT 1 FROM channels WHERE title = ?", (title,)).fetchone() is not None

    def has_checked_lines(self) -> bool:
        return self.execute("SELECT 1 FROM channel_lines WHERE channel = 0 LIMIT 1").fetchone() is not None

    def list_whole_channels(self) -> set[int]:
        return {number for (number,) in self.execute("SELECT id FROM channels WHERE whole = 1 AND archived = 0")}

    def read_snapshot(self) -> LinesSnapshot:
        """The channels read whole by the rules they have, the rest, and every line checked."""
        ranges: dict[int, list[tuple[str, int, int]]] = {}
        for channel_id, sequence, start, end in self.execute("""
            SELECT channel, seqnum_id, line_start, line_end
              FROM channel_lines
              JOIN sequences ON sequences.id = sequence
            """):
            ranges.setdefault(channel_id, []).append((sequence, start, end))
        channels = self.read_channels()
        whole = self.list_whole_channels()
        last_times = dict(self.execute("SELECT id, last_us FROM channels"))
        every = LineRanges.from_ranges(ranges.get(ALL_LINES, ()))
        snapshots = {
            channel.id: ChannelSnapshot(
                channel,
                LineRanges.from_ranges(ranges.get(channel.id, ())),
                last_times[channel.id]
            )
            for channel in channels
        }
        return LinesSnapshot(
            every,
            {
                number: each
                for number, each in snapshots.items()
                if number in whole
            },
            {
                number: replace(each, lines=each.lines.intersect_lines(every))  # evicted while it was archived
                for number, each in snapshots.items()
                if number not in whole
            }
        )

    def read_counted_lines(self) -> dict[FileKey, int]:
        """Each file whose count is whole: the number of the newest line in it."""
        return {
            FileKey(sequence, line_first): line_last
            for sequence, line_first, line_last in self.execute("""
                SELECT seqnum_id, line_first, line_last
                  FROM journal_files
                  JOIN sequences ON sequences.id = sequence
                 WHERE whole = 1
                """)
        }

    def read_scopes(self) -> dict[int, LineScope]:
        pairs: dict[int, list[tuple[int, int]]] = {}
        for scope, channel_id, priority in self.execute("SELECT scope, channel, priority FROM line_scopes"):
            pairs.setdefault(scope, []).append((channel_id, priority))
        return {scope: frozenset(each) for scope, each in pairs.items()}

    def list_whole_files(self) -> list[int]:
        return [file for (file,) in self.execute("SELECT id FROM journal_files WHERE whole = 1")]

    def read_file_counts(self, files: list[int]) -> tuple[ScopeTallies, FieldTally]:
        """The files' together. A stored scope may name a channel archived or deleted since: several are one then."""
        matcher, tallies, names = ScopeMatcher(self.read_channels()), ScopeTallies(), FieldTally()
        scopes = {
            number: matcher.narrow_scope(scope)
            for number, scope in self.read_scopes().items()
        }
        chosen = (json.dumps(files),)
        for scope, boot, priority, name, value, lines in self.execute("""
            SELECT scope, boot, priority, field, value, SUM(lines)
              FROM file_tallies
             WHERE file IN (SELECT value FROM json_each(?))
             GROUP BY scope, boot, priority, field, file_tallies.value
            """, chosen):
            tallies.add_scope(scopes[scope]).tally[(boot, priority, name, value)] += lines
        for scope, boot, priority, minute, lines in self.execute("""
            SELECT scope, boot, priority, minute, SUM(lines)
              FROM file_minutes
             WHERE file IN (SELECT value FROM json_each(?))
             GROUP BY scope, boot, priority, minute
            """, chosen):
            tallies.add_scope(scopes[scope]).minutes.setdefault((boot, priority), Counter())[minute] += lines
        for name, lines, example in self.execute("""
            SELECT name, SUM(lines), MIN(example)
              FROM file_fields
             WHERE file IN (SELECT value FROM json_each(?))
             GROUP BY name
            """, chosen):
            names.lines[name], names.examples[name] = lines, example
        return tallies, names

    def read_signals(self) -> dict[int, Signals]:
        """Of every whole file, by channel, the archived ones left out."""
        signals: dict[int, Signals] = {}
        for channel_id, hour, level, last_us in self.execute("""
            SELECT channel, hour, file_signals.level, MAX(file_signals.last_us)
              FROM file_signals
              JOIN journal_files ON journal_files.id = file
              JOIN channels ON channels.id = channel
             WHERE journal_files.whole = 1 AND archived = 0
             GROUP BY channel, hour, file_signals.level
            """):
            signals.setdefault(channel_id, {})[(hour, level)] = last_us
        return signals

    def read_channels(self) -> tuple[Channel, ...]:
        """The active ones, by level, then number."""
        return tuple(channel for channel in self.read_every_channel() if not channel.archived_us)

    def read_archived_channels(self) -> tuple[Channel, ...]:
        """By level, then number."""
        return tuple(channel for channel in self.read_every_channel() if channel.archived_us)

    def read_every_channel(self) -> tuple[Channel, ...]:
        params_by_channel: dict[int, list[str]] = {}
        for channel_id, params in self.execute("SELECT channel, params FROM rules ORDER BY id"):
            params_by_channel.setdefault(channel_id, []).append(params)
        markers_by_channel: dict[int, list[Marker]] = {}
        for channel_id, level, params in self.execute("SELECT channel, level, params FROM markers ORDER BY id"):
            marker = Marker(level, rule_from_query_string(params))
            markers_by_channel.setdefault(channel_id, []).append(marker)
        rows = self.select_rows(ChannelRow, f"""
            SELECT {ChannelRow.SELECT_COLUMNS}
              FROM channels
             ORDER BY (SELECT rank FROM levels WHERE levels.id = level), id
            """)
        return tuple(
            self.compose_channel(row, params_by_channel[row.id], tuple(markers_by_channel.get(row.id, ())))
            for row in rows
        )

    def read_notes(self, channel_id: int) -> list[ChannelNote]:
        """The newest first."""
        choices = self.read_note_choices()
        notes = self.select_rows(NoteRow, f"""
            SELECT {NoteRow.SELECT_COLUMNS}
              FROM notes
             WHERE channel = ?
             ORDER BY time_us DESC, id DESC
            """, (channel_id,))
        return [
            ChannelNote(**vars(note), choices=choices.get(note.id, ()))
            for note in notes
        ]

    def read_note_choices(self) -> dict[int, tuple[NoteChoice, ...]]:
        """The last a note offered, by note, of every channel; a note that never did is not in it."""
        return {
            note_id: choices  # the last ask of a note is the last written here
            for (note_id, _), choices in self.read_choice_lists().items()
        }

    def read_choice_lists(self) -> dict[tuple[int, int], tuple[NoteChoice, ...]]:
        """By note and writing_us, the oldest first, of deleted notes too."""
        rows = self.select_rows(NoteChoice, f"""
            SELECT {NoteChoice.SELECT_COLUMNS}
              FROM note_choices
             ORDER BY note, writing_us, position
            """)
        return {
            key: tuple(choices)
            for key, choices in groupby(rows, key=lambda choice: (choice.note, choice.writing_us))
        }

    def read_note(self, channel_id: int, note_id: int) -> ChannelNote:
        note = self.select_row(NoteRow, f"""
            SELECT {NoteRow.SELECT_COLUMNS}
              FROM notes
             WHERE channel = ? AND id = ?
            """, (channel_id, note_id))
        if note is None:
            raise NoSuchNote(f"channel {compose_channel_name(channel_id)} has no note {note_id}")
        return ChannelNote(**vars(note), choices=self.read_note_choices().get(note_id, ()))

    def read_note_writings(self, channel_id: int) -> list[NoteWriting]:
        """Of the channel's notes, the deleted ones too, the newest first."""
        choice_lists = self.read_choice_lists()
        choices_by_writing = choice_lists | {
            (choice.note, choice.pick_us): (choice,)
            for choices in choice_lists.values()
            for choice in choices
            if choice.pick_us
        }
        writings = self.select_rows(NoteWritingRow, f"""
            SELECT {NoteWritingRow.SELECT_COLUMNS}
              FROM note_writings
             WHERE channel = ?
             ORDER BY id DESC
            """, (channel_id,))
        return [
            NoteWriting(**vars(writing), choices=choices_by_writing.get((writing.note, writing.time_us), ()))
            for writing in writings
        ]

    def read_fix_notes(self) -> list[FixNote]:
        """Every channel's, the oldest first."""
        choices = self.read_note_choices()
        notes = self.select_rows(FixNoteRow, f"""
            SELECT {FixNoteRow.SELECT_COLUMNS}
              FROM notes
             WHERE state <> ''
             ORDER BY id
            """)
        return [
            FixNote(**vars(note), choices=choices.get(note.id, ()))
            for note in notes
        ]

    def count_waiting_notes(self) -> dict[int, int]:
        """By channel: those the owner has to decide on; one with none is not in it."""
        return dict(self.execute("SELECT channel, count(*) FROM notes WHERE state = 'waiting' GROUP BY channel"))

    def read_workflow_template(self) -> WorkflowTemplate:
        """The one in use; its body '': the default."""
        newest = self.select_row(WorkflowTemplate, f"""
            SELECT {WorkflowTemplate.SELECT_COLUMNS}
              FROM workflow_templates
             ORDER BY id DESC
             LIMIT 1
            """)
        return newest or WorkflowTemplate("", "")

    def read_workflow_prefixes(self) -> WorkflowPrefixes:
        """A text '': its default."""
        newest = self.select_row(WorkflowPrefixes, f"""
            SELECT {WorkflowPrefixes.SELECT_COLUMNS}
              FROM workflow_prefixes
             ORDER BY id DESC
             LIMIT 1
            """)
        return newest or WorkflowPrefixes("", "", "proactive")

    def count_notes(self) -> dict[int, int]:
        """By channel; one with none is not in it."""
        return dict(self.execute("SELECT channel, count(*) FROM notes GROUP BY channel"))

    @staticmethod
    def compose_channel(row: ChannelRow, rules: list[str], markers: tuple[Marker, ...]) -> Channel:
        """A relative since= counted from now."""
        since_us = parse_time(row.since) if row.since else 0
        return Channel(
            id=row.id,
            title=row.title,
            level=row.level,
            checked=row.checked == 1,
            this_boot=row.boot == "this",
            since_us=since_us,
            visit_us=row.visit_us,
            mark_sorted=row.mark_sorted == 1,
            columns=parse_columns(row.columns),
            rules=tuple(
                rule_from_query_string(params)
                for params in rules
            ),
            since=row.since,
            markers=markers,
            archived_us=row.archived,
        )


class ChannelsDBWriting(ChannelsDBReading, WriteConnection):
    POOR_LOGGING_TITLE: ClassVar[str] = "Poor Logging"

    def add_preset_levels(self) -> None:
        self.executemany(
            "INSERT INTO levels (id, title, color, rank) VALUES (?, ?, ?, ?)",
            [
                ("top-priority", "Top priority", "red", 0),
                ("low-priority", "Low priority", "yellow", 1),
                ("no-priority", "No priority", "blue", 2),
                (NOISE_LEVEL, "Noise", "", 3),
            ],
        )

    def add_poor_logging_channel(self) -> None:
        """Lines whose source has a tool's name, and containers podman made a name up for. It only
        observes: a poor line may report a real issue. since -24h: a source fixed a day ago is out."""
        self.add_channel(
            ChannelSettings(
                title=self.POOR_LOGGING_TITLE,
                level="no-priority",
                boot="all",
                since="-24h",
                columns=""
            ),
            (
                rule_from_query_string(
                    "pick=ident:make&pick=ident:python&pick=ident:python3&pick=ident:node&pick=ident:bash&pick=ident:sh"
                ),
                rule_from_query_string(
                    "pick=ident:podman&re=1&q=container create .*[ (,]name=[a-z]%2B_[a-z]%2B[0-9]?[,)]"
                ),
            ),
            markers=(Marker("warning", rule_from_query_string("re=1&q=^")),)
        )

    def add_channel(self, settings: ChannelSettings, rules: tuple[Rule, ...], checked: bool = False,
                    markers: tuple[Marker, ...] = ()) -> int:
        """Its id. Unchecked: the owner has yet to look at it. ValueError: a value the view would refuse."""
        self.check_channel(0, settings, rules)
        self.reset_file_counts()
        added = self.execute("""
            INSERT INTO channels (title, level, checked, boot, since, columns, mark_sorted)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                settings.title,
                settings.level,
                checked,
                settings.boot,
                settings.since,
                settings.columns,
                settings.mark_sorted == "yes",
            ))
        self.store_rules(added.lastrowid, rules)
        self.store_markers(added.lastrowid, markers)
        return added.lastrowid

    def change_channel(self, channel_id: int, settings: ChannelSettings, rules: tuple[Rule, ...],
                       markers: tuple[Marker, ...]) -> None:
        """By the owner, so checked. Its lines are found anew only when a rule changed."""
        self.check_channel(channel_id, settings, rules)
        self.check_active_channel(channel_id)
        terms = list_count_terms(self.read_channels())
        self.execute("""
            UPDATE channels
               SET title = ?, level = ?, checked = 1, boot = ?, since = ?, columns = ?, mark_sorted = ?
             WHERE id = ?
            """, (
                settings.title,
                settings.level,
                settings.boot,
                settings.since,
                settings.columns,
                settings.mark_sorted == "yes",
                channel_id,
            ))
        before = self.execute("SELECT params FROM rules WHERE channel = ? ORDER BY id", (channel_id,)).fetchall()
        after = [
            (rule_to_query_string(rule),)
            for rule in rules
        ]
        if before != after:
            self.execute("DELETE FROM rules WHERE channel = ?", (channel_id,))
            self.store_rules(channel_id, rules)
        self.execute("DELETE FROM markers WHERE channel = ?", (channel_id,))
        self.store_markers(channel_id, markers)
        if list_count_terms(self.read_channels()) != terms:
            self.reset_file_counts()

    def move_channel(self, channel_id: int, level_id: str) -> None:
        """To another level, by the owner, so checked."""
        self.check_active_channel(channel_id)
        if self.read_channel(channel_id).level != level_id:
            self.reset_file_counts()
        self.execute("UPDATE channels SET level = ?, checked = 1 WHERE id = ?", (level_id, channel_id))

    def archive_channel(self, channel_id: int) -> None:
        """Nothing is counted anew: the files' counts are read without it (read_file_counts)."""
        self.check_active_channel(channel_id)
        self.execute("UPDATE channels SET archived = ? WHERE id = ?", (time.time_ns() // 1000, channel_id))

    def restore_channel(self, channel_id: int, later_files: list[FileKey]) -> None:
        """later_files: those with a line after the archive. It is not whole until the census has read
        them; the lines it had before stay its own."""
        if not self.read_channel(channel_id).archived_us:  # NoSuchChannel
            raise ValueError(f"channel {channel_id} is not archived")
        [(whole,)] = self.execute("SELECT whole FROM channels WHERE id = ?", (channel_id,)).fetchall()
        if whole:
            self.executemany("""
                UPDATE journal_files
                   SET whole = 0
                 WHERE line_first = ? AND sequence = (SELECT id FROM sequences WHERE seqnum_id = ?)
                """, [(key.line_first, key.sequence) for key in later_files])
        else:
            self.reset_file_counts()
        self.execute("UPDATE channels SET archived = 0, whole = 0 WHERE id = ?", (channel_id,))

    def delete_channel(self, channel_id: int) -> None:
        """With its notes; what was written in them stays in note_writings."""
        if channel_id in BUILT_IN_NAMES:
            raise ValueError(f"channel {compose_channel_name(channel_id)} is built in, not to be deleted")
        self.read_channel(channel_id)  # NoSuchChannel
        self.execute("DELETE FROM rules WHERE channel = ?", (channel_id,))
        self.execute("DELETE FROM markers WHERE channel = ?", (channel_id,))
        self.execute("DELETE FROM notes WHERE channel = ?", (channel_id,))
        self.execute("DELETE FROM channel_lines WHERE channel = ?", (channel_id,))
        self.execute("DELETE FROM file_signals WHERE channel = ?", (channel_id,))
        self.execute("DELETE FROM channels WHERE id = ?", (channel_id,))

    def check_active_channel(self, channel_id: int) -> None:
        """A channel there is, and not archived: a change of one would need a count of it."""
        if channel_id in BUILT_IN_NAMES:
            raise ValueError(f"channel {compose_channel_name(channel_id)} is built in, not to be changed")
        if self.read_channel(channel_id).archived_us:  # NoSuchChannel
            raise ValueError(f"channel {channel_id} is archived: restore it first")

    def check_channel(self, channel_id: int, settings: ChannelSettings, rules: tuple[Rule, ...]) -> None:
        """channel_id: whose title it may keep; 0, a new one's."""
        title = settings.title
        if not title.strip() or re.search(r"[\x00-\x1f\x7f]", title):
            raise ValueError(f"channel title {title!r}: empty, or a control character in it")
        if same := self.execute("SELECT id FROM channels WHERE title = ? AND id <> ?", (title, channel_id)).fetchone():
            raise ValueError(f"channel {same[0]} has the title {title!r} already")
        if settings.boot not in ("this", "all"):
            raise ValueError(f"channel boot {settings.boot!r} is not this or all")
        if settings.mark_sorted not in ("yes", "no"):
            raise ValueError(f"channel mark_sorted {settings.mark_sorted!r} is not yes or no")
        if settings.since:
            parse_time(settings.since)
        parse_columns(settings.columns)
        if self.execute("SELECT 1 FROM levels WHERE id = ?", (settings.level,)).fetchone() is None:
            names = ", ".join(row.id for row in self.read_levels())
            raise ValueError(f"channel level {settings.level!r} is not one of {names}")
        if not rules:
            raise ValueError("channel: no rule, so no line would be in it")

    def mark_channel_visit(self, channel_id: int) -> None:
        self.execute("UPDATE channels SET visit_us = ? WHERE id = ?", (time.time_ns() // 1000, channel_id))

    def add_rule(self, channel_id: int, rule: Rule) -> None:
        self.check_active_channel(channel_id)
        self.store_rules(channel_id, (rule,))
        self.reset_file_counts()

    def add_note(self, channel_id: int, title: str, body: str, writer: NoteWriter, state: str = "", choices: tuple[str, ...] = ()) -> int:
        """Its id."""
        self.check_note_state(state)
        if state in ("approved", "revise"):
            raise ValueError(f"note state {state!r}: the owner decides on a note that is there, so not at its create")
        self.read_channel(channel_id)  # NoSuchChannel
        self.check_note(title, body)
        self.check_note_choices(state, choices)
        self.check_note_writer(writer)
        time_us = time.time_ns() // 1000

        added = self.execute("""
            INSERT INTO notes (channel, time_us, title, body, user, host, model, session, ip, state, state_us)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                channel_id,
                time_us,
                title,
                body,
                writer.user,
                writer.host,
                writer.model,
                writer.session,
                writer.ip,
                state,
                time_us if state else 0,
            ))
        self.store_note_choices(added.lastrowid, time_us, choices)
        self.store_note_writing(added.lastrowid, "create", time_us, writer)
        return added.lastrowid

    def change_note(self, channel_id: int, note_id: int, title: str, body: str, writer: NoteWriter, choices: tuple[str, ...] = ()) -> None:
        """Its writer is from now on the one who changed it; one the owner decided on waits again, its choices given anew."""
        note = self.read_note(channel_id, note_id)
        state = "waiting" if note.state in ("approved", "revise") else note.state
        self.check_note(title, body)
        self.check_note_choices(state, choices)
        self.check_note_writer(writer)
        time_us = time.time_ns() // 1000

        self.execute("""
            UPDATE notes
               SET time_us = ?, title = ?, body = ?, user = ?, host = ?, model = ?, session = ?, ip = ?
             WHERE id = ?
            """, (time_us, title, body, writer.user, writer.host, writer.model, writer.session, writer.ip, note_id))
        if state != note.state:
            self.execute("UPDATE notes SET state = ?, state_us = ? WHERE id = ?", (state, time_us, note_id))
        self.store_note_choices(note_id, time_us, choices)
        self.store_note_writing(note_id, "update", time_us, writer)

    def change_note_state(self, channel_id: int, note_id: int, state: str, choices: tuple[str, ...], writer: NoteWriter) -> None:
        """The text, its time and its writer stay; who changed the state is in the history."""
        assert state != "approved", "an approval takes a choice: approve_note"
        self.read_note(channel_id, note_id)  # NoSuchNote
        self.check_note_state(state)
        self.check_note_choices(state, choices)
        self.check_note_writer(writer)
        time_us = time.time_ns() // 1000

        self.execute("UPDATE notes SET state = ?, state_us = ? WHERE id = ?", (state, time_us, note_id))
        self.store_note_choices(note_id, time_us, choices)
        self.store_note_writing(note_id, "state", time_us, writer)

    def approve_note(self, channel_id: int, note_id: int, position: int, writer: NoteWriter) -> NoteChoice:
        """The choice taken."""
        note = self.read_note(channel_id, note_id)
        if note.state != "waiting":
            raise ValueError(f"note {note_id} does not wait for an approval, it is: {NOTE_STATES[note.state]}")
        choice = next((choice for choice in note.choices if choice.position == position), None)
        if choice is None:
            raise ValueError(f"note {note_id} has no choice {position}, its choices are 1 to {len(note.choices)}")
        self.check_note_writer(writer)
        time_us = time.time_ns() // 1000

        self.execute("""
            UPDATE note_choices
               SET pick_us = ?
             WHERE note = ? AND writing_us = ? AND position = ?
            """, (time_us, note_id, choice.writing_us, position))
        self.execute("UPDATE notes SET state = 'approved', state_us = ? WHERE id = ?", (time_us, note_id))
        self.store_note_writing(note_id, "state", time_us, writer)
        return choice

    def store_owner_choice(self, channel_id: int, note_id: int, read_us: int, position: int, comment: str, writer: NoteWriter) -> None:
        """The page's approval, a note of its own too."""
        self.check_text_read(channel_id, note_id, read_us)
        choice = self.approve_note(channel_id, note_id, position, writer)
        body = f"{position}. {choice.title}"
        if comment.strip():
            body = f"{body}\n\n{comment}"
        self.add_note(channel_id, f"Owner on note {note_id}: approved, choice {position}", body, writer)

    def send_note_back(self, channel_id: int, note_id: int, read_us: int, comment: str, writer: NoteWriter) -> None:
        self.check_text_read(channel_id, note_id, read_us)
        if not comment.strip():
            raise ValueError("Write in the comment what has to change")
        self.add_note(channel_id, f"Owner on note {note_id}: revise", comment, writer)
        self.change_note_state(channel_id, note_id, "revise", (), writer)

    def check_text_read(self, channel_id: int, note_id: int, read_us: int) -> None:
        """read_us: the note's time_us as the owner read it. A decision is on that text and its choices."""
        note = self.read_note(channel_id, note_id)
        if note.state != "waiting" or max(note.time_us, note.state_us) != read_us:
            raise ValueError(f"note {note_id} was changed after you opened it. Close this window and open it again")

    def store_note_choices(self, note_id: int, writing_us: int, choices: tuple[str, ...]) -> None:
        """Beside those it had."""
        self.executemany("INSERT INTO note_choices (note, writing_us, position, title) VALUES (?, ?, ?, ?)", [
            (note_id, writing_us, position, choice)
            for position, choice in enumerate(choices, 1)
        ])

    @staticmethod
    def check_note_choices(state: str, choices: tuple[str, ...]) -> None:
        """Only a note that waits has any to offer."""
        if state != "waiting" and choices:
            raise ValueError("note choice: only a note with state=waiting takes choice=")
        if state == "waiting" and not 1 <= len(choices) <= NoteChoice.CHOICES_MAX:
            raise ValueError(
                f"note choice: {len(choices)} given. A note that waits for the owner takes 1 to {NoteChoice.CHOICES_MAX} choice=, "
                "each an action the owner may pick, the one you recommend first"
            )
        for choice in choices:
            if not choice.strip() or len(choice) > NoteChoice.TITLE_MAX or re.search(r"[\x00-\x1f\x7f]", choice):
                raise ValueError(f"note choice {choice!r}: empty, longer than {NoteChoice.TITLE_MAX} characters, or a control character in it")
        if len(set(choices)) != len(choices):
            raise ValueError("note choice: the same one twice")

    def delete_note(self, channel_id: int, note_id: int, writer: NoteWriter) -> None:
        self.read_note(channel_id, note_id)  # NoSuchNote
        self.check_note_writer(writer)
        self.store_note_writing(note_id, "delete", time.time_ns() // 1000, writer)
        self.execute("DELETE FROM notes WHERE id = ?", (note_id,))

    def store_note_writing(self, note_id: int, action: str, time_us: int, writer: NoteWriter) -> None:
        """In the transaction of the writing itself, the text as the note has it now."""
        self.execute("""
            INSERT INTO note_writings (note, channel, action, time_us, title, body, user, host, model, session, ip, state)
            SELECT id, channel, ?, ?, title, body, ?, ?, ?, ?, ?, state
              FROM notes
             WHERE id = ?
            """, (action, time_us, writer.user, writer.host, writer.model, writer.session, writer.ip, note_id))

    @staticmethod
    def check_note(title: str, body: str) -> None:
        if not title.strip() or re.search(r"[\x00-\x1f\x7f]", title):
            raise ValueError(f"note title {title!r}: empty, or a control character in it")
        if not body.strip() or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", body):
            raise ValueError("note body: empty, or a control character in it")

    @staticmethod
    def check_note_state(state: str) -> None:
        if state not in NOTE_STATES:
            raise ValueError(f"note state {state!r} is not empty, waiting, approved, revise or blocked")

    @staticmethod
    def check_note_writer(writer: NoteWriter) -> None:
        for name in ("user", "host", "model", "session"):
            value = getattr(writer, name)
            if not value.strip() or re.search(r"[\x00-\x1f\x7f]", value):
                raise ValueError(
                    f"note {name} {value!r}: empty, or a control character in it. "
                    "Required on every create, update and delete of a note: user=, host=, model= and session=. How to fill them: view.md?open=manual"
                )

    def add_workflow_template(self, template: WorkflowTemplate) -> None:
        """In use from now on. ValueError: no title of its own, or no text."""
        if not template.title.strip() or re.search(r"[\x00-\x1f\x7f]", template.title):
            raise ValueError(f"template title {template.title!r}: empty, or a control character in it")
        if template.title.strip().casefold() == WorkflowTemplate.DEFAULT_TITLE.casefold():
            raise ValueError(f"{WorkflowTemplate.DEFAULT_TITLE} is the one Journalist brings: give yours another title")
        if not template.body.strip() or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", template.body):
            raise ValueError("template text: empty, or a control character in it")
        self.store_workflow_template(template)

    def reset_workflow_template(self) -> None:
        """The default is in use; the owner's own stay in their rows."""
        self.store_workflow_template(WorkflowTemplate("", ""))

    def store_workflow_template(self, template: WorkflowTemplate) -> None:
        self.execute(
            "INSERT INTO workflow_templates (title, body, time_us) VALUES (?, ?, ?)",
            (template.title, template.body, time.time_ns() // 1000)
        )

    def add_workflow_prefixes(self, prefixes: WorkflowPrefixes) -> None:
        """In use from now on."""
        assert prefixes.active in WorkflowPrefixes.TITLES, f"workflow prefix {prefixes.active!r}"
        for kind, title in WorkflowPrefixes.TITLES.items():
            if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", getattr(prefixes, kind)):
                raise ValueError(f"the text of {title!r}: a control character in it")
        self.execute(
            "INSERT INTO workflow_prefixes (proactive, asking, active, time_us) VALUES (?, ?, ?, ?)",
            (prefixes.proactive, prefixes.asking, prefixes.active, time.time_ns() // 1000)
        )

    def add_marker(self, channel_id: int, marker: Marker) -> None:
        self.check_active_channel(channel_id)
        self.store_markers(channel_id, (marker,))
        self.reset_file_counts()

    def store_markers(self, channel_id: int, markers: tuple[Marker, ...]) -> None:
        """After those it has."""
        self.executemany(
            "INSERT INTO markers (channel, level, params) VALUES (?, ?, ?)",
            [
                (channel_id, marker.level, rule_to_query_string(marker.rule))
                for marker in markers
            ]
        )

    def store_rules(self, channel_id: int, rules: tuple[Rule, ...]) -> None:
        """Beside those it has; its lines are to be found anew."""
        self.executemany(
            "INSERT INTO rules (channel, params) VALUES (?, ?)",
            [
                (channel_id, rule_to_query_string(rule))
                for rule in rules
            ]
        )
        self.execute("DELETE FROM channel_lines WHERE channel = ?", (channel_id,))
        self.execute("UPDATE channels SET whole = 0, last_us = 0 WHERE id = ?", (channel_id,))

    def reset_file_counts(self) -> None:
        """A line counts otherwise from now on: every file is to be read anew."""
        self.execute("UPDATE journal_files SET whole = 0")

    def number_scopes(self, scopes: Iterable[LineScope]) -> dict[LineScope, int]:
        numbers = {scope: number for number, scope in self.read_scopes().items()}
        fresh = [scope for scope in scopes if scope not in numbers]
        numbers |= {scope: number for number, scope in enumerate(fresh, max(numbers.values(), default=0) + 1)}
        self.executemany(
            "INSERT INTO line_scopes (scope, channel, priority) VALUES (?, ?, ?)",
            [
                (numbers[scope], channel_id, priority)
                for scope in fresh
                for channel_id, priority in scope
            ]
        )
        return numbers

    def store_file_count(self, count: FileCount) -> None:
        """Beside the file's lines up to counted_to, which are there; 0: in place of what is there.
        Not whole before mark_files_whole(). A table's rows are one statement: executemany gives the
        GIL up at each row, and the loaders hand it back 5 ms later, the file's write lock kept.
        An archived channel is not in the count: with no line after the archive the file would not be read
        at the restore, so the archive's time goes back to before the count's oldest line."""
        minutes = {
            minute
            for lines in count.scopes.by_scope.values()
            for per_minute in lines.minutes.values()
            for minute in per_minute
        }
        if minutes:  # none: a file with no line since its count
            self.execute(
                "UPDATE channels SET archived = ? WHERE archived > ?",
                (min(minutes) * 60_000_000 - 1, max(minutes) * 60_000_000)
            )

        sequence = self.number_sequences((count.key.sequence,))[count.key.sequence]
        place = (sequence, count.key.line_first)
        if count.counted_to:
            update = self.execute("""
                UPDATE journal_files
                   SET line_last = ?, whole = 0
                 WHERE sequence = ? AND line_first = ? AND line_last = ?
                """, (count.line_last, *place, count.counted_to))
            assert update.rowcount == 1, f"{count.key}: no count up to {count.counted_to} to add to"
        else:
            rows = self.execute("SELECT id FROM journal_files WHERE sequence = ? AND line_first = ?", place).fetchall()
            self.delete_file_rows(rows)
            self.execute("INSERT INTO journal_files (sequence, line_first, line_last) VALUES (?, ?, ?)", (*place, count.line_last))
        [(file,)] = self.execute("SELECT id FROM journal_files WHERE sequence = ? AND line_first = ?", place).fetchall()

        numbers = self.number_scopes(count.scopes.by_scope)
        self.execute("""
            INSERT INTO file_tallies (file, scope, boot, priority, field, value, lines)
            SELECT value ->> 0,
                   value ->> 1,
                   value ->> 2,
                   value ->> 3,
                   value ->> 4,
                   value ->> 5,
                   value ->> 6
              FROM json_each(?)
             WHERE true
            ON CONFLICT DO UPDATE SET lines = lines + excluded.lines
            """, (json.dumps([
                (file, numbers[scope], *key, lines)
                for scope, tally in count.scopes.by_scope.items()
                for key, lines in tally.tally.items()
            ]),))
        self.execute("""
            INSERT INTO file_minutes (file, scope, boot, priority, minute, lines)
            SELECT value ->> 0,
                   value ->> 1,
                   value ->> 2,
                   value ->> 3,
                   value ->> 4,
                   value ->> 5
              FROM json_each(?)
             WHERE true
            ON CONFLICT DO UPDATE SET lines = lines + excluded.lines
            """, (json.dumps([
                (file, numbers[scope], *key, minute, lines)
                for scope, tally in count.scopes.by_scope.items()
                for key, per_minute in tally.minutes.items()
                for minute, lines in per_minute.items()
            ]),))
        self.execute("""
            INSERT INTO file_fields (file, name, lines, example)
            SELECT value ->> 0,
                   value ->> 1,
                   value ->> 2,
                   value ->> 3
              FROM json_each(?)
             WHERE true
            ON CONFLICT DO UPDATE SET lines = lines + excluded.lines
            """, (json.dumps([
                (file, name, lines, count.names.examples[name])
                for name, lines in count.names.lines.items()
            ]),))
        self.execute("""
            INSERT INTO file_signals (file, channel, hour, level, last_us)
            SELECT value ->> 0,
                   value ->> 1,
                   value ->> 2,
                   value ->> 3,
                   value ->> 4
              FROM json_each(?)
             WHERE true
            ON CONFLICT DO UPDATE SET last_us = max(last_us, excluded.last_us)
            """, (json.dumps([
                (file, channel_id, hour, level, last_us)
                for channel_id, signals in count.signals.items()
                for (hour, level), last_us in signals.items()
            ]),))

    def mark_files_whole(self, keys: list[FileKey], channels: tuple[Channel, ...]) -> None:
        """Files just counted, channel_lines has their lines. channels: they were counted by;
        changed since, the files are left to the walk that comes."""
        if list_count_terms(channels) != list_count_terms(self.read_channels()):
            return
        numbers = dict(self.execute("SELECT seqnum_id, id FROM sequences"))
        self.executemany(
            "UPDATE journal_files SET whole = 1 WHERE sequence = ? AND line_first = ?",
            [(numbers[key.sequence], key.line_first) for key in keys]
        )

    def drop_files(self, keys: set[FileKey]) -> GoneFiles:
        """Every file but these."""
        gone = {
            file: (FileKey(sequence, line_first), line_last)
            for file, sequence, line_first, line_last in self.execute("""
                SELECT journal_files.id, seqnum_id, line_first, line_last
                  FROM journal_files
                  JOIN sequences ON sequences.id = sequence
                """)
            if FileKey(sequence, line_first) not in keys
        }
        scopes, names = self.read_file_counts(list(gone))
        self.delete_file_rows([(file,) for file in gone])
        return GoneFiles(tuple(gone.values()), scopes, names)

    def delete_file_rows(self, files: list[tuple[int]]) -> None:
        self.executemany("DELETE FROM file_tallies WHERE file = ?", files)
        self.executemany("DELETE FROM file_minutes WHERE file = ?", files)
        self.executemany("DELETE FROM file_fields WHERE file = ?", files)
        self.executemany("DELETE FROM file_signals WHERE file = ?", files)
        self.executemany("DELETE FROM journal_files WHERE id = ?", files)

    def store_line_ranges(self, tallies: ChannelTallies, sequence: str, line_last: int) -> None:
        """A sequence's ranges up to a line, in place of those there: lines before it were evicted."""
        number = self.number_sequences((sequence,))[sequence]
        for channel_id in (ALL_LINES, *(channel.id for channel in tallies.channels)):
            ranges = tallies.by_channel[channel_id].lines.by_sequence.get(sequence, SequenceRanges())
            self.execute(
                "DELETE FROM channel_lines WHERE channel = ? AND sequence = ? AND line_start <= ?",
                (channel_id, number, line_last + 1)  # + 1: what is left of a range the eviction cut
            )
            self.executemany(
                "INSERT INTO channel_lines (channel, sequence, line_start, line_end) VALUES (?, ?, ?, ?)",
                [
                    (channel_id, number, start, end)
                    for start, end in zip(ranges.starts, ranges.ends)
                    if start <= line_last + 1
                ]
            )

    def number_sequences(self, sequences: Iterable[str]) -> dict[str, int]:
        self.executemany("INSERT OR IGNORE INTO sequences (seqnum_id) VALUES (?)", [(each,) for each in sequences])
        return dict(self.execute("SELECT seqnum_id, id FROM sequences"))

    def store_walk(self, tallies: ChannelTallies) -> int:
        """After every file was read: each channel's ranges as they are now. A range no line is
        left of goes, a sequence too. The rows gone; a channel whose rules changed meanwhile is
        left out: its own walk comes."""
        rules = {channel.id: channel.rules for channel in self.read_channels()}
        current = [channel for channel in tallies.channels if rules.get(channel.id) == channel.rules]
        numbers = self.number_sequences(tallies.by_channel[ALL_LINES].lines.by_sequence)

        gone = 0
        for channel_id in (ALL_LINES, *(channel.id for channel in current)):
            lines = {
                (numbers[sequence], start, end)
                for sequence, start, end in tallies.by_channel[channel_id].lines
            }
            rows = set(self.execute("""
                SELECT sequence, line_start, line_end
                  FROM channel_lines
                 WHERE channel = ?
                """, (channel_id,)))
            self.executemany(
                "DELETE FROM channel_lines WHERE channel = ? AND sequence = ? AND line_start = ?",
                [(channel_id, sequence, start) for sequence, start, _ in rows - lines]
            )
            self.executemany(
                "INSERT INTO channel_lines (channel, sequence, line_start, line_end) VALUES (?, ?, ?, ?)",
                [(channel_id, sequence, start, end) for sequence, start, end in lines - rows]
            )
            gone += len(rows - lines)

        self.execute("""
            DELETE FROM sequences
             WHERE id NOT IN (SELECT sequence FROM channel_lines WHERE channel = 0)
               AND id NOT IN (SELECT sequence FROM journal_files)
            """)
        self.execute("DELETE FROM line_scopes WHERE scope NOT IN (SELECT scope FROM file_tallies)")
        last_times = [
            (tallies.by_channel[channel.id].last_us, channel.id)
            for channel in current
        ]
        self.executemany(
            "UPDATE channels SET whole = 1, last_us = ? WHERE id = ?",
            last_times
        )
        return gone

    def store_appended_lines(self, tallies: ChannelTallies) -> None:
        """The ranges the follower touched since the last store. A channel not whole is left out:
        its walk comes."""
        whole = self.list_whole_channels()
        numbers = self.number_sequences(tallies.by_channel[ALL_LINES].lines.by_sequence)
        for channel_id in (ALL_LINES, *(channel.id for channel in tallies.channels if channel.id in whole)):
            tally = tallies.by_channel[channel_id]
            ranges = [
                (channel_id, numbers[sequence], start, end)
                for sequence, first in tally.unstored.items()
                for start, end in tally.lines.by_sequence[sequence].list_ranges_from(first)
            ]
            firsts: dict[int, int] = {}
            for _, sequence, start, _ in ranges:
                firsts[sequence] = min(firsts.get(sequence, start), start)
            self.executemany(
                "DELETE FROM channel_lines WHERE channel = ? AND sequence = ? AND line_start >= ?",
                [(channel_id, sequence, first) for sequence, first in firsts.items()]
            )
            self.executemany(
                "INSERT INTO channel_lines (channel, sequence, line_start, line_end) VALUES (?, ?, ?, ?)",
                ranges
            )
        self.executemany(
            "UPDATE channels SET last_us = ? WHERE id = ? AND whole = 1",
            [
                (tallies.by_channel[channel.id].last_us, channel.id)
                for channel in tallies.channels
            ]
        )


class ChannelsDB(DB):
    READING, WRITING = ChannelsDBReading, ChannelsDBWriting
    DB_DIR = f"{RAM_CHOICE_PATH.parent}/"
    table: ChannelsTables

    def __init__(self):
        super().__init__("channels.db3")

    def make(self) -> None:
        super().make()
        with self.writing() as db:
            db.add_preset_levels()

    def open_line_jumps(self, channel: Channel) -> LineJumps | None:
        """None: a channel it needs is archived or not read whole yet, the lines are found by the rules."""
        db = self.reading()
        hiding = list_hiding_channels(channel.id, db.read_channels()) if channel.id in BUILT_IN_NAMES else ()
        line_jumps = LineJumps(db, channel, tuple(each.id for each in hiding))
        if line_jumps.follow_store():
            return line_jumps
        line_jumps.close()
        return None

    def check_as_writer(self) -> None:
        """At the service's start and at an install: the writer's open brings an older file to the
        code's tables, then its pages are checked. Missing: MissingDocument."""
        with self.writing() as db:
            [(verdict,)] = db.execute("PRAGMA quick_check(1)").fetchall()
        if verdict != "ok":
            raise DatabaseDamaged(self.db_file, verdict)


def main() -> None:
    """make install: the file made, or the one there checked."""
    channels = ChannelsDB()
    if os.path.exists(channels.db_file):
        channels.check_as_writer()
        print(f"checked: {channels.db_file}")
    else:
        channels.make()
        print(f"made: {channels.db_file}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
