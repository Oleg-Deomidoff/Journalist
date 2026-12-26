# SPDX-License-Identifier: AGPL-3.0-only
import os

# gannet.db reads DOCUMENTS_DIR at import: set before pytest imports it
os.environ.setdefault('DOCUMENTS_DIR', '/tmp/gannet-tests/')
# a census in a test saves its count there, not over this machine's own
os.environ['XDG_STATE_HOME'] = '/tmp/journalist-tests/state'

import pytest

from gannet import deadline
from gannet.db.db import release_database
from gannet.utils.mqueue_guard import MQueueGuard
from journalist.channels import ChannelsDB


@pytest.fixture(scope="session", autouse=True)
def _mqueue_guard(request):
    """Autouse and session-scoped, so it is set up before every other fixture
    and torn down after all of them — nothing legitimate still holds a queue
    by then, and a name carrying this pid can only be this run's."""
    guard = MQueueGuard.now()
    yield guard
    reported = guard.stale_before_run() + guard.unjudged()
    terminal = request.config.pluginmanager.getplugin("terminalreporter")
    for line in reported:
        terminal.write_line(f"MQUEUE not this run's to fail on: {line}")
    guard.assert_released()


@pytest.fixture(autouse=True)
def _mqueue_attribution(_mqueue_guard, request):
    yield
    _mqueue_guard.attribute(request.node.nodeid)


@pytest.fixture(autouse=True)
def deadline_watcher():
    with deadline.watching():
        yield


@pytest.fixture
def channels_db(tmp_path, monkeypatch):
    """A channels.db3 of the test's own, its levels in, no channel."""
    monkeypatch.setattr(ChannelsDB, "DB_DIR", f"{tmp_path}/")
    db = ChannelsDB()
    db.make()
    yield db
    release_database(db.db_file)
