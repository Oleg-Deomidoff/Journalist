# SPDX-License-Identifier: AGPL-3.0-only
"""start_failure.py — Journalist did not start: the request that started it gets the reason, as HTTP 500."""

from __future__ import annotations

import socket
import time
from http.server import BaseHTTPRequestHandler
from socketserver import TCPServer

from gannet.linux import mqueue


def describe_start_failure(exc: Exception) -> str:
    cause = exc.__cause__ or exc  # a thread's StartFailed carries what it died of
    if isinstance(cause, mqueue.PermissionsError):
        return "no permission to create a POSIX message queue in /dev/mqueue; MAYBE: in a container, SELinux refuses it?"
    return f"{type(cause).__name__}: {cause}"


def serve_start_failure(listen_sock: socket.socket, reason: str, seconds: float = 10.0) -> None:
    """WHY seconds: systemd starts Journalist again at the next request; one failure per 10 s stays
    under its start limit, past which it closes the socket and nothing answers."""

    class Refusal(BaseHTTPRequestHandler):
        timeout = 2  # a connection that sends nothing

        def do_GET(self) -> None:
            self.send_error(500, "Journalist did not start", reason)

        do_HEAD = do_POST = do_DELETE = do_GET

    with TCPServer(("127.0.0.1", 0), Refusal, bind_and_activate=False) as server:
        server.socket.close()
        server.socket = listen_sock
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            server.timeout = left
            server.handle_request()
