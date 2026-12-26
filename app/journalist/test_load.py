# SPDX-License-Identifier: AGPL-3.0-only
"""load.py — which of the journal's directories give no line."""

import pytest

import journalist.load as load
from journalist.load import NoJournalAccess, check_journal_access, list_unreadable_dirs


@pytest.fixture
def machine_dir(tmp_path, monkeypatch):
    """The persistent journal with one machine and two files; the volatile one is missing."""
    monkeypatch.setattr(load, "JOURNAL_DIRS", (str(tmp_path / "run"), str(tmp_path / "var")))
    path = tmp_path / "var" / "a32b10a6"
    path.mkdir(parents=True)
    (path / "system.journal").touch()
    (path / "user-1000.journal").touch()
    yield path
    path.parent.chmod(0o755)
    path.chmod(0o755)


def test_a_missing_directory_is_no_error(machine_dir):
    assert list_unreadable_dirs() == []


def test_the_journal_directory_refused(machine_dir):
    machine_dir.parent.chmod(0)
    assert list_unreadable_dirs() == [str(machine_dir.parent)]


def test_a_machine_directory_refused(machine_dir):
    machine_dir.chmod(0)
    assert list_unreadable_dirs() == [str(machine_dir)]


def test_every_file_refused(machine_dir):
    for file in machine_dir.iterdir():
        file.chmod(0)
    assert list_unreadable_dirs() == [str(machine_dir)]


def test_one_file_that_reads_is_enough(machine_dir):
    (machine_dir / "system.journal").chmod(0)
    assert list_unreadable_dirs() == []


def test_a_directory_with_no_journal_file_is_no_error(machine_dir):
    for file in machine_dir.iterdir():
        file.unlink()
    assert list_unreadable_dirs() == []


def test_no_file_that_reads_is_no_access(machine_dir):
    check_journal_access()
    machine_dir.chmod(0)
    with pytest.raises(NoJournalAccess, match=str(machine_dir)):
        check_journal_access()


def test_a_refused_directory_beside_one_that_reads_is_access(machine_dir):
    other = machine_dir.parent / "b1"
    other.mkdir(mode=0)
    check_journal_access()
    other.chmod(0o755)
