# SPDX-License-Identifier: AGPL-3.0-only
"""start_failure.py — the reason reaches whoever asked for the page."""

import http.client
import socket
import threading

from gannet.linux import mqueue
from gannet.thread import StartFailed
from journalist.load import NoJournalAccess
from journalist.start_failure import describe_start_failure, serve_start_failure


def test_each_request_gets_500_with_the_reason():
    with socket.create_server(("127.0.0.1", 0)) as listen_sock:
        port = listen_sock.getsockname()[1]
        server = threading.Thread(target=serve_start_failure, args=(listen_sock, "cannot read <x>", 1.0))
        server.start()
        for method in ("GET", "POST"):
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            client.request(method, "/view.md")
            response = client.getresponse()
            assert response.status == 500
            assert "cannot read &lt;x&gt;" in response.read().decode()
        server.join(5)
        assert not server.is_alive()


def test_a_threads_death_is_described_by_its_cause():
    failure = StartFailed("journal-source died at its start")
    failure.__cause__ = mqueue.PermissionsError(13, "Permission denied")
    assert "/dev/mqueue" in describe_start_failure(failure)


def test_any_other_failure_is_described_by_its_class_and_text():
    assert describe_start_failure(NoJournalAccess("cannot read /x")) == "NoJournalAccess: cannot read /x"
