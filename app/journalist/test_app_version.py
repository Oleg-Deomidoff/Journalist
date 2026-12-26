# SPDX-License-Identifier: AGPL-3.0-only
import subprocess

import pytest

from journalist import app_version
from journalist.app_version import APP_VERSION, compose_version_line, read_commit


@pytest.fixture(autouse=True)
def fresh_read(monkeypatch):
    monkeypatch.delenv("JOURNALIST_COMMIT", raising=False)
    read_commit.cache_clear()
    yield
    read_commit.cache_clear()


def _run_git(folder, *args) -> str:
    git = ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@t", *args]
    return subprocess.run(git, capture_output=True, text=True, check=True).stdout.strip()


def test_a_checkout_shows_its_commit_and_that_files_were_changed(monkeypatch, tmp_path):
    monkeypatch.setattr(app_version, "CHECKOUT_PATH", tmp_path)
    (tmp_path / "file").write_text("1")
    _run_git(tmp_path, "init", "-q")
    _run_git(tmp_path, "add", "file")
    _run_git(tmp_path, "commit", "-q", "-m", "one")
    _run_git(tmp_path, "tag", "-a", "-m", "t", "some-tag")
    commit = _run_git(tmp_path, "rev-parse", "--short", "HEAD")
    assert compose_version_line() == f"Version {APP_VERSION}, commit {commit}", "the hash, not the tag's name"

    (tmp_path / "file").write_text("2")
    assert read_commit() == commit, "as at the start"
    read_commit.cache_clear()
    assert read_commit() == f"{commit}-dirty"


def test_an_image_shows_the_commit_its_build_was_given(monkeypatch, tmp_path):
    monkeypatch.setattr(app_version, "CHECKOUT_PATH", tmp_path)
    monkeypatch.setenv("JOURNALIST_COMMIT", "ad21362")
    assert compose_version_line() == f"Version {APP_VERSION}, commit ad21362"


def test_a_plain_folder_shows_the_version_alone(monkeypatch, tmp_path):
    monkeypatch.setattr(app_version, "CHECKOUT_PATH", tmp_path)
    assert compose_version_line() == f"Version {APP_VERSION}"
