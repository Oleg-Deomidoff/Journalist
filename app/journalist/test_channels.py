# SPDX-License-Identifier: AGPL-3.0-only
"""channels.db3: made with its levels, a channel read back as it was added, bad values refused."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import replace

import pytest

from gannet.db.db import MissingDocument, SchemaOlderThanCode, release_database
from journalist.channels import ChannelNote, ChannelSettings, ChannelsDB, NoSuchChannel, NoteChoice, NoteWriter, WorkflowPrefixes, WorkflowTemplate
from journalist.channels_md import read_new_channel
from journalist.source import LevelMatcher, Marker, RuleMatcher
from journalist.view_url import rule_from_query_string

_DISK = rule_from_query_string("prio=err&q=nvme")


@pytest.fixture
def channels(tmp_path, monkeypatch):
    monkeypatch.setattr(ChannelsDB, "DB_DIR", f"{tmp_path}/")
    db = ChannelsDB()
    db.make()
    yield db
    release_database(db.db_file)


def test_a_new_file_holds_the_preset_levels_in_order(channels):
    channels.check()
    with channels.reading() as db:
        rows = db.execute("SELECT id FROM levels ORDER BY rank").fetchall()
    assert rows == [("top-priority",), ("low-priority",), ("no-priority",), ("noise",)]


@pytest.mark.parametrize("ident, message, is_poor", [
    ("make", "make: *** [test] Error 1", True),
    ("python3", "started", True),
    ("podman", "container create 4bd5 (image=localhost/box:latest, name=eloquent_swanson, version=1)", True),
    ("podman", "container create 4bd5 (image=localhost/box:latest, name=quirky_borg3)", True),
    ("podman", "container create 4bd5 (image=localhost/box:latest, name=box-inventory-test, version=1)", False),
    ("podman", "container start 4bd5 (image=localhost/box:latest, name=eloquent_swanson)", False),
    ("journalist", "listening", False),
])
def test_poor_logging_holds_lines_no_one_can_place_and_warns(channels, ident, message, is_poor):
    with channels.writing() as db:
        assert not db.has_channel_title(db.POOR_LOGGING_TITLE)
        db.add_poor_logging_channel()
        assert db.has_channel_title(db.POOR_LOGGING_TITLE)
        [channel] = db.read_channels()
    raw = {"SYSLOG_IDENTIFIER": ident.encode(), "MESSAGE": message.encode(), "PRIORITY": b"6"}
    assert any(RuleMatcher(rule).matches_line(raw, message) for rule in channel.rules) == is_poor
    assert LevelMatcher((channel,)).read_line_level(channel.id, raw) == "warning"
    assert not channel.mark_sorted


def test_a_channel_is_read_back_with_its_rules_in_order_and_unchecked(channels):
    kernel = rule_from_query_string("pick=ident%3Akernel")
    with channels.writing() as db:
        number = db.add_channel(ChannelSettings("disk", "top-priority", "all", "-24h", "time,_PID,msg"), (_DISK,))
        db.add_rule(number, kernel)
    with channels.reading() as db:
        channel = db.read_channel(number)
    assert (channel.title, channel.level, channel.checked, channel.this_boot) == ("disk", "top-priority", False, False)
    assert channel.columns == ("time", "_PID", "msg") and channel.rules == (_DISK, kernel)
    assert abs(channel.since_us - (time.time() - 86400) * 1_000_000) < 5_000_000


@pytest.mark.parametrize("title, level, boot, since, columns", [
    ("", "noise", "this", "", ""),
    ("a\tb", "noise", "this", "", ""),
    ("a", "loud", "this", "", ""),
    ("a", "noise", "yesterday", "", ""),
    ("a", "noise", "this", "soon", ""),
    ("a", "noise", "this", "", "nope"),
])
def test_a_bad_value_raises_and_adds_no_row(channels, title, level, boot, since, columns):
    with pytest.raises(ValueError), channels.writing() as db:
        db.add_channel(ChannelSettings(title, level, boot, since, columns), (_DISK,))
    with channels.reading() as db:
        assert db.execute("SELECT count(*) FROM channels").fetchone() == (0,)


def test_no_such_channel_and_no_file_raise(channels, tmp_path, monkeypatch):
    with channels.reading() as db, pytest.raises(NoSuchChannel, match="no channel 9"):
        db.read_channel(9)
    with channels.writing() as db, pytest.raises(NoSuchChannel):
        db.add_rule(9, _DISK)
    monkeypatch.setattr(ChannelsDB, "DB_DIR", f"{tmp_path}/none/")
    with pytest.raises(MissingDocument):
        ChannelsDB().check()


def test_the_writers_open_brings_a_file_of_step_1_to_the_codes_tables(channels):
    release_database(channels.db_file)
    old = sqlite3.connect(channels.db_file)
    old.executescript("ALTER TABLE channels DROP COLUMN archived; ALTER TABLE channels DROP COLUMN visit_us; ALTER TABLE channels DROP COLUMN mark_sorted; ALTER TABLE channels DROP COLUMN whole; ALTER TABLE channels DROP COLUMN last_us; DROP TABLE channel_lines; DROP TABLE sequences; DELETE FROM metadata WHERE name IN ('channel_lines', 'sequences'); UPDATE metadata SET version = 0 WHERE name = 'channels';")
    old.close()
    with pytest.raises(SchemaOlderThanCode):
        channels.reading()
    channels.check_as_writer()
    with channels.writing() as db:
        db.mark_channel_visit(db.add_channel(ChannelSettings("disk", "noise", "all", "", ""), (_DISK,)))
    with channels.reading() as db:
        [channel] = db.read_channels()
    assert abs(channel.visit_us - time.time() * 1_000_000) < 5_000_000


def test_channels_come_by_level_then_number_and_a_title_is_one_channels(channels):
    with channels.writing() as db:
        for title, level in (("a", "noise"), ("b", "top-priority"), ("c", "noise"), ("d", "top-priority")):
            db.add_channel(ChannelSettings(title, level, "all", "", ""), (_DISK,))
    with channels.reading() as db:
        assert [channel.title for channel in db.read_channels()] == ["b", "d", "a", "c"]
    with pytest.raises(ValueError, match="channel 1 has the title"), channels.writing() as db:
        db.add_channel(ChannelSettings("a", "noise", "all", "", ""), (_DISK,))


def test_a_channel_only_observes_unless_made_to_mark_sorted(channels):
    with channels.writing() as db:
        db.add_channel(ChannelSettings("observes", "noise", "all", "", ""), (_DISK,))
        db.add_channel(ChannelSettings("marks", "noise", "all", "", "", "yes"), (_DISK,))
    with channels.reading() as db:
        assert [channel.mark_sorted for channel in db.read_channels()] == [False, True]
    with pytest.raises(ValueError, match="mark_sorted 'maybe'"), channels.writing() as db:
        db.add_channel(ChannelSettings("x", "noise", "all", "", "", "maybe"), (_DISK,))


def test_a_file_with_channels_has_them_only_observe_when_the_column_comes(channels):
    with channels.writing() as db:
        db.add_channel(ChannelSettings("disk", "noise", "all", "", ""), (_DISK,))
    release_database(channels.db_file)
    old = sqlite3.connect(channels.db_file)
    old.executescript("ALTER TABLE channels DROP COLUMN archived; ALTER TABLE channels DROP COLUMN mark_sorted; ALTER TABLE channels DROP COLUMN whole; ALTER TABLE channels DROP COLUMN last_us; UPDATE metadata SET version = 1 WHERE name = 'channels';")
    old.close()
    channels.check_as_writer()
    with channels.reading() as db:
        [channel] = db.read_channels()
    assert channel.title == "disk" and not channel.mark_sorted


def test_a_move_changes_the_level_alone_and_is_the_owners(channels):
    settings = ChannelSettings("disk", "noise", "all", "", "time,msg", "yes")
    with channels.writing() as db:
        number = db.add_channel(settings, (_DISK,), markers=(Marker("err", _DISK),))
        db.execute("UPDATE channels SET whole = 1")
        before = db.read_channel(number)
        db.move_channel(number, "top-priority")
        assert db.list_whole_channels() == {number}
        assert db.read_channel(number) == replace(before, level="top-priority", checked=True)
        with pytest.raises(NoSuchChannel):
            db.move_channel(99, "noise")


def test_a_change_keeps_the_lines_unless_a_rule_changed(channels):
    settings = ChannelSettings("disk", "noise", "all", "-24h", "")
    with channels.writing() as db:
        number = db.add_channel(settings, (_DISK,))
        db.execute("UPDATE channels SET whole = 1")
        db.change_channel(number, replace(settings, title="Disk", level="top-priority", mark_sorted="yes"), (_DISK,), ())
        assert db.list_whole_channels() == {number}
    with channels.reading() as db:
        channel = db.read_channel(number)
    assert (channel.title, channel.level, channel.mark_sorted, channel.since, channel.checked) == ("Disk", "top-priority", True, "-24h", True)

    other = rule_from_query_string("q=scsi")
    with channels.writing() as db:
        db.change_channel(number, settings, (other, _DISK), ())
        assert db.list_whole_channels() == set()
    with channels.reading() as db:
        assert db.read_channel(number).rules == (other, _DISK)


def test_a_change_refused_leaves_the_channel_as_it_was(channels):
    settings = ChannelSettings("disk", "noise", "all", "", "")
    with channels.writing() as db:
        db.add_channel(settings, (_DISK,))
        db.add_channel(replace(settings, title="net"), (_DISK,))
    with channels.reading() as db:
        before = db.read_channels()
    for number, changed, rules, words in (
        (1, replace(settings, title="net"), (_DISK,), "channel 2 has the title"),
        (1, replace(settings, since="soon"), (_DISK,), "soon"),
        (1, settings, (), "no rule"),
        (9, replace(settings, title="new"), (_DISK,), "no channel 9"),
    ):
        with pytest.raises(ValueError, match=words), channels.writing() as db:
            db.change_channel(number, changed, rules, ())
    with channels.reading() as db:
        assert db.read_channels() == before


def test_an_older_file_gains_the_notes_table_and_keeps_its_channels(channels):
    with channels.writing() as db:
        db.add_channel(ChannelSettings("disk", "noise", "all", "", ""), (_DISK,))
        db.execute("DROP TABLE notes")
        db.execute("DELETE FROM metadata WHERE name = 'notes'")
    release_database(channels.db_file)

    channels.check_as_writer()
    with channels.writing() as db:
        note_id = db.add_note(1, "title", "one\ntwo", NoteWriter("oleg", "stem", "opus", "s-1", "10.0.0.1"))
    with channels.reading() as db:
        assert db.read_note(1, note_id).body == "one\ntwo" and db.read_channel(1).title == "disk"
        assert db.count_notes() == {1: 1}


def test_an_older_files_notes_are_kept_and_have_no_writer(channels):
    with channels.writing() as db:
        db.add_channel(ChannelSettings("disk", "noise", "all", "", ""), (_DISK,))
        db.execute("DROP TABLE notes")
        db.execute("DROP TABLE note_writings")
        db.execute("DELETE FROM metadata WHERE name = 'note_writings'")
        db.execute("""
            CREATE TABLE notes (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                channel INTEGER NOT NULL,
                time_us INTEGER NOT NULL,
                title   TEXT NOT NULL,
                body    TEXT NOT NULL
            )
            """)
        db.execute("INSERT INTO notes (channel, time_us, title, body) VALUES (1, 5, 'old', 'text')")
        db.execute("UPDATE metadata SET version = 0 WHERE name = 'notes'")
    release_database(channels.db_file)

    channels.check_as_writer()
    writer = NoteWriter("oleg", "stem", "opus", "s-1", "10.0.0.1")
    with channels.writing() as db:
        note_id = db.add_note(1, "new", "text", writer)
    with channels.reading() as db:
        assert db.read_note(1, 1) == ChannelNote(1, 5, "old", "text", "", "", "", "", "")
        note = db.read_note(1, note_id)
        assert NoteWriter(note.user, note.host, note.model, note.session, note.ip) == writer
        assert [(writing.note, writing.action, writing.time_us, writing.body, writing.user) for writing in db.read_note_writings(1)] == [
            (note_id, "create", note.time_us, "text", "oleg"),
            (1, "snapshot", 5, "text", ""),
        ]


def test_an_approval_is_of_the_text_and_a_changed_text_waits_again(channels):
    writer = NoteWriter("oleg", "stem", "opus", "s-1", "10.0.0.1")
    with channels.writing() as db:
        db.add_channel(ChannelSettings("disk", "noise", "all", "", ""), (_DISK,))
        db.add_note(1, "plain", "text", writer)
        with pytest.raises(ValueError, match="approved"):
            db.add_note(1, "Fix", "do it", writer, "approved")
        note_id = db.add_note(1, "Fix", "do it", writer, "waiting", ("Do it",))
        written_us = db.read_note(1, note_id).time_us

        db.approve_note(1, note_id, 1, replace(writer, session="s-2"))
        note = db.read_note(1, note_id)
        assert (note.state, note.time_us, note.session) == ("approved", written_us, "s-1") and note.state_us >= written_us
        assert [(fix.id, fix.state) for fix in db.read_fix_notes()] == [(note_id, "approved")]

        db.change_note(1, note_id, "Fix", "do more", writer, ("Do more",))
        note = db.read_note(1, note_id)
        assert note.state == "waiting" and [choice.title for choice in note.choices] == ["Do more"]
        assert [(each.action, each.state, each.session) for each in db.read_note_writings(1) if each.note == note_id] == [
            ("update", "waiting", "s-1"),
            ("state", "approved", "s-2"),
            ("create", "waiting", "s-1"),
        ]
        with pytest.raises(ValueError, match="'done'"):
            db.change_note_state(1, note_id, "done", (), writer)


@pytest.fixture
def waiting_note(channels):
    """Its id, on channel 1, with two choices."""
    with channels.writing() as db:
        db.add_channel(ChannelSettings("disk", "noise", "all", "", ""), (_DISK,))
        return db.add_note(1, "Fix", "do it", _WRITER, "waiting", ("Stop it", "Start it"))


_WRITER = NoteWriter("oleg", "stem", "opus", "s-1", "10.0.0.1")
_OWNER = NoteWriter("owner", "10.0.0.9", "human", "page", "10.0.0.9")


def test_the_owners_choice_is_marked_and_a_note_of_its_own_and_nothing_waits_any_more(channels, waiting_note):
    with channels.writing() as db:
        assert db.count_waiting_notes() == {1: 1}
        read_us = db.read_note(1, waiting_note).state_us
        db.store_owner_choice(1, waiting_note, read_us, 2, "after\nsix", _OWNER)
        fix = db.read_note(1, waiting_note)
        assert fix.state == "approved" and [choice.title for choice in fix.choices if choice.pick_us] == ["Start it"]
        [decision] = [note for note in db.read_notes(1) if note.id != waiting_note]
        assert (decision.title, decision.body, decision.model) == (f"Owner on note {waiting_note}: approved, choice 2", "2. Start it\n\nafter\nsix", "human")
        assert db.count_waiting_notes() == {}
        [fix_note] = db.read_fix_notes()
        assert fix_note.choices == fix.choices
        with pytest.raises(ValueError, match="changed after you opened it"):
            db.store_owner_choice(1, waiting_note, read_us, 1, "", _OWNER)


def test_a_note_sent_back_needs_the_comment_and_waits_again_once_rewritten(channels, waiting_note):
    with channels.writing() as db:
        read_us = db.read_note(1, waiting_note).state_us
        with pytest.raises(ValueError, match="what has to change"):
            db.send_note_back(1, waiting_note, read_us, " ", _OWNER)
        assert db.count_waiting_notes() == {1: 1}
        db.send_note_back(1, waiting_note, read_us, "why stop?", _OWNER)
        assert db.read_note(1, waiting_note).state == "revise" and db.count_waiting_notes() == {}
        assert (db.read_notes(1)[0].title, db.read_notes(1)[0].body) == (f"Owner on note {waiting_note}: revise", "why stop?")
        assert len(db.read_note(1, waiting_note).choices) == 2, "the comment may speak of them"
        with pytest.raises(ValueError, match="0 given"):
            db.change_note(1, waiting_note, "Fix", "clearer", _WRITER)
        db.change_note(1, waiting_note, "Fix", "clearer", _WRITER, ("Start it",))
        assert db.count_waiting_notes() == {1: 1}


def test_a_decision_on_a_text_or_choices_the_owner_did_not_read_is_refused(channels, waiting_note):
    with channels.writing() as db:
        read_us = db.read_note(1, waiting_note).state_us
        db.change_note_state(1, waiting_note, "waiting", ("Delete it",), _WRITER)
        for decide in (
            lambda: db.store_owner_choice(1, waiting_note, read_us, 1, "", _OWNER),
            lambda: db.send_note_back(1, waiting_note, read_us, "no", _OWNER),
        ):
            with pytest.raises(ValueError, match="changed after you opened it"):
                decide()
        assert db.read_note(1, waiting_note).state == "waiting" and len(db.read_notes(1)) == 1


@pytest.mark.parametrize("state, choices, message", [
    ("waiting", (), "0 given"),
    ("waiting", tuple("abcdef"), "6 given"),
    ("waiting", ("a", "a"), "twice"),
    ("waiting", ("a\nb",), "control character"),
    ("waiting", ("x" * 101,), "longer than 100"),
    ("", ("a",), "only a note with state=waiting"),
    ("blocked", ("a",), "only a note with state=waiting"),
])
def test_only_a_note_that_waits_takes_choices_one_to_five_of_a_line_each(channels, waiting_note, state, choices, message):
    with channels.writing() as db:
        with pytest.raises(ValueError, match=message):
            db.add_note(1, "Fix", "text", _WRITER, state, choices)
        with pytest.raises(ValueError, match="no choice 3"):
            db.approve_note(1, waiting_note, 3, _WRITER)


def _writing_choices(db) -> list[tuple[str, str, list[tuple[str, bool]]]]:
    """The history of channel 1's fix note, the oldest first."""
    return [
        (writing.action, writing.state, [(choice.title, choice.pick_us > 0) for choice in writing.choices])
        for writing in reversed(db.read_note_writings(1))
        if writing.title == "Fix"
    ]


def test_what_was_offered_and_taken_stays_when_the_note_changes_or_is_deleted(channels, waiting_note):
    offered = [("Stop it", False), ("Start it", True)]
    with channels.writing() as db:
        db.store_owner_choice(1, waiting_note, db.read_note(1, waiting_note).state_us, 2, "", _OWNER)
        db.change_note_state(1, waiting_note, "blocked", (), _WRITER)
        assert [(choice.title, choice.pick_us > 0) for choice in db.read_note(1, waiting_note).choices] == offered

        db.change_note_state(1, waiting_note, "waiting", ("Delete it",), _WRITER)
        assert [choice.title for choice in db.read_note(1, waiting_note).choices] == ["Delete it"], "the last ask alone is open"
        db.approve_note(1, waiting_note, 1, _WRITER)
        db.delete_note(1, waiting_note, _WRITER)
        assert _writing_choices(db) == [
            ("create", "waiting", offered),
            ("state", "approved", [("Start it", True)]),
            ("state", "blocked", []),
            ("state", "waiting", [("Delete it", True)]),
            ("state", "approved", [("Delete it", True)]),
            ("delete", "approved", []),
        ]


def test_the_choices_of_an_older_file_are_bound_to_the_writing_that_offered_them(channels, waiting_note):
    with channels.writing() as db:
        db.store_owner_choice(1, waiting_note, db.read_note(1, waiting_note).state_us, 2, "", _OWNER)
        before = db.read_note(1, waiting_note).choices
        db.execute("ALTER TABLE note_choices RENAME TO newer")
        db.execute("""
            CREATE TABLE note_choices (
                note INTEGER NOT NULL, position INTEGER NOT NULL, title TEXT NOT NULL, pick_us INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (note, position)
            ) WITHOUT ROWID
            """)
        db.execute("INSERT INTO note_choices SELECT note, position, title, pick_us FROM newer")
        db.execute("DROP TABLE newer")
        db.execute("UPDATE metadata SET version = 0 WHERE name = 'note_choices'")
    release_database(channels.db_file)
    channels.check_as_writer()
    with channels.reading() as db:
        assert db.read_note(1, waiting_note).choices == before


def test_a_note_that_waits_in_an_older_file_gets_approve_as_its_choice(channels, waiting_note):
    with channels.writing() as db:
        db.execute("DROP TABLE note_choices")
        db.execute("DELETE FROM metadata WHERE name = 'note_choices'")
        db.execute("UPDATE metadata SET version = 3 WHERE name = 'notes'")
    release_database(channels.db_file)
    channels.check_as_writer()
    with channels.reading() as db:
        note = db.read_note(1, waiting_note)
        assert note.choices == (NoteChoice(waiting_note, note.state_us, 1, "Approve"),)


def test_markers_are_read_back_in_order_replaced_by_a_change_and_an_older_file_gains_their_table(channels):
    bad, good = Marker("err", rule_from_query_string("q=failed")), Marker("good", rule_from_query_string("q=done&prio=info"))
    settings = ChannelSettings("sync", "noise", "all", "", "")
    with channels.writing() as db:
        number = db.add_channel(settings, (_DISK,), markers=(bad,))
        db.add_marker(number, good)
        assert db.read_channel(number).markers == (bad, good)
        db.change_channel(number, settings, (_DISK,), (good,))
        assert db.read_channel(number).markers == (good,)
        with pytest.raises(NoSuchChannel):
            db.add_marker(9, bad)
        db.execute("DROP TABLE markers")
        db.execute("DELETE FROM metadata WHERE name = 'markers'")
    release_database(channels.db_file)
    channels.check_as_writer()
    with channels.reading() as db:
        assert db.read_channel(number).markers == ()


def test_a_post_without_boot_makes_a_channel_of_every_boot_and_machine():
    settings, _ = read_new_channel({"title": ["x"], "level": ["noise"], "q": ["a"]})
    assert settings.boot == "all"


def test_the_newest_workflow_template_is_in_use_and_a_reset_keeps_the_owners(channels):
    with channels.writing() as db:
        assert db.read_workflow_template() == WorkflowTemplate("", ""), "none saved: the default"
        db.add_workflow_template(WorkflowTemplate("Mine", "one\ntwo\n"))
        db.add_workflow_template(WorkflowTemplate("Mine 2", "three"))
        assert db.read_workflow_template() == WorkflowTemplate("Mine 2", "three")
        db.reset_workflow_template()
        assert db.read_workflow_template() == WorkflowTemplate("", "")
        assert db.execute("SELECT title FROM workflow_templates ORDER BY id").fetchall() == [("Mine",), ("Mine 2",), ("",)]


@pytest.mark.parametrize("title, body", [("", "x"), ("a\tb", "x"), (" default template", "x"), ("Mine", " \n"), ("Mine", "a\x00")])
def test_a_workflow_template_without_its_own_title_or_a_text_is_refused(channels, title, body):
    with channels.writing() as db, pytest.raises(ValueError):
        db.add_workflow_template(WorkflowTemplate(title, body))


def test_the_newest_workflow_prefixes_are_in_use_and_none_saved_is_proactive(channels):
    with channels.writing() as db:
        assert db.read_workflow_prefixes() == WorkflowPrefixes("", "", "proactive")
        db.add_workflow_prefixes(WorkflowPrefixes("act", "", "proactive"))
        db.add_workflow_prefixes(WorkflowPrefixes("act", "ask", "asking"))
        assert db.read_workflow_prefixes() == WorkflowPrefixes("act", "ask", "asking")
        with pytest.raises(ValueError, match="Asks first"):
            db.add_workflow_prefixes(WorkflowPrefixes("", "a\x00", "asking"))
        assert db.execute("SELECT count(*) FROM workflow_prefixes").fetchone() == (2,)


def test_the_writers_open_adds_the_prefixes_table_to_an_older_file(channels):
    release_database(channels.db_file)
    old = sqlite3.connect(channels.db_file)
    old.executescript("DROP TABLE workflow_prefixes; DELETE FROM metadata WHERE name = 'workflow_prefixes';")
    old.close()
    channels.check_as_writer()
    with channels.reading() as db:
        assert db.read_workflow_prefixes() == WorkflowPrefixes("", "", "proactive")


def test_the_writers_open_adds_the_templates_table_to_an_older_file(channels):
    release_database(channels.db_file)
    old = sqlite3.connect(channels.db_file)
    old.executescript("DROP TABLE workflow_templates; DELETE FROM metadata WHERE name = 'workflow_templates';")
    old.close()
    channels.check_as_writer()
    with channels.reading() as db:
        assert db.read_workflow_template() == WorkflowTemplate("", "")


def test_an_archived_channel_stands_apart_takes_no_change_and_a_restore_keeps_its_level(channels):
    settings = ChannelSettings("disk", "top-priority", "all", "", "")
    with channels.writing() as db:
        number = db.add_channel(settings, (_DISK,))
        db.archive_channel(number)
        assert db.read_channels() == () and [each.id for each in db.read_archived_channels()] == [number]
        assert abs(db.read_channel(number).archived_us - time.time() * 1_000_000) < 5_000_000, "its URL opens it"
        for change in (
            lambda: db.archive_channel(number),
            lambda: db.change_channel(number, settings, (_DISK,), ()),
            lambda: db.move_channel(number, "noise"),
            lambda: db.add_rule(number, _DISK),
            lambda: db.add_marker(number, Marker("err", _DISK)),
        ):
            with pytest.raises(ValueError, match="archived: restore it first"):
                change()
        db.restore_channel(number, [])
        [channel] = db.read_channels()
        assert (channel.level, channel.archived_us, channel.rules) == ("top-priority", 0, (_DISK,))
        with pytest.raises(ValueError, match="not archived"):
            db.restore_channel(number, [])


def test_a_delete_takes_the_channel_and_its_notes_and_leaves_their_history(channels):
    with channels.writing() as db:
        number = db.add_channel(ChannelSettings("disk", "noise", "all", "", ""), (_DISK,), markers=(Marker("err", _DISK),))
        db.add_note(number, "title", "text", NoteWriter("oleg", "stem", "opus", "s-1", "10.0.0.1"))
        db.delete_channel(number)
        assert db.count_notes() == {} and [each.body for each in db.read_note_writings(number)] == ["text"]
        assert [db.execute(f"SELECT count(*) FROM {table}").fetchone() for table in ("channels", "rules", "markers")] == [(0,)] * 3
        with pytest.raises(NoSuchChannel):
            db.delete_channel(number)
        for built_in in (0, -1, -2):
            with pytest.raises(ValueError, match="built in"):
                db.delete_channel(built_in)


def test_the_writers_open_adds_the_archived_column_and_every_channel_is_active(channels):
    with channels.writing() as db:
        db.add_channel(ChannelSettings("disk", "noise", "all", "", ""), (_DISK,))
        version = db.execute("SELECT version FROM metadata WHERE name = 'channels'").fetchone()[0]
    release_database(channels.db_file)
    old = sqlite3.connect(channels.db_file)
    old.executescript(f"ALTER TABLE channels DROP COLUMN archived; UPDATE metadata SET version = {version - 1} WHERE name = 'channels';")
    old.close()
    channels.check_as_writer()
    with channels.reading() as db:
        assert [channel.archived_us for channel in db.read_channels()] == [0]
