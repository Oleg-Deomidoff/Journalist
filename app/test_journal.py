# SPDX-License-Identifier: AGPL-3.0-only
"""journal.py's port: GET /view.md peeked off the WebSocket's and answered by the server's route."""

from __future__ import annotations

import html
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import wsproto
import wsproto.events as wse

from gannet import ipc
from gannet.linux import mqueue
import journal as journal_module
from journal import JournalSession, JournalWSServer
from gannet.db.db import release_database
from gannet.websocket.file_reply import ClientLeft
from journalist.census import JournalCensus
from journalist.channels import ChannelSettings, ChannelsDB, WorkflowPrefixes, WorkflowTemplate
from journalist.open_md import render_manual
from journalist.source import JournalSource
from journalist.workflow_md import WORKFLOW_TEMPLATE
from journalist.view_url import rule_from_query_string


PAGE_ROOT = Path(__file__).parent.parent / "http/static"


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setattr(ChannelsDB, "DB_DIR", f"{tmp_path}/")
    channels = ChannelsDB()
    channels.make()
    with channels.writing() as db:
        db.add_channel(ChannelSettings("errors or systemd", "top-priority", "all", "", "prio,ident,msg"), (rule_from_query_string("prio=err"),))
        db.add_rule(1, rule_from_query_string("pick=ident%3Asystemd"))
    sock_path = str(tmp_path / "journal.sock")
    with (
        JournalSource(label="test-journal-source", channels_db=channels) as source,
        JournalCensus(label="test-journal-census", channels_db=channels) as census,
        JournalWSServer(source, census, channels, (PAGE_ROOT,), path=sock_path, label="test-journal", conn_class=JournalSession),
    ):
        yield sock_path
    release_database(channels.db_file)
    for label in ("test-journal", "test-journal-source", "test-journal-census"):
        if os.path.exists("/dev/mqueue" + ipc.thread_queue(label)):
            mqueue.unlink_message_queue(ipc.thread_queue(label))


_WRITER = "&user=oleg&host=stem&model=opus&session=s-1"


def _get(sock_path: str, target: str, method: str = "GET", body: str = "", origin: str = "", prefix: str = "", client_ip: str = "") -> tuple[bytes, bytes]:
    extra = f"Content-Length: {len(body.encode())}\r\n" if method == "POST" else ""
    extra += f"Origin: {origin}\r\n" if origin else ""
    extra += f"X-Forwarded-Prefix: {prefix}\r\n" if prefix else ""
    extra += f"X-Forwarded-For: {client_ip}\r\n" if client_ip else ""
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(30)
    client.connect(sock_path)
    client.sendall(f"{method} {target} HTTP/1.1\r\nHost: localhost\r\nAccept: text/markdown\r\n{extra}\r\n{body}".encode())
    response = b""
    while chunk := client.recv(65536):
        response += chunk
    client.close()
    head, body = response.split(b"\r\n\r\n", 1)
    return head, body


def test_view_md_is_the_routes_markdown_with_its_refresh_header(served):
    head, body = _get(served, "/view.md?prio=err&refresh=7")
    assert head.startswith(b"HTTP/1.1 200 OK\r\n")
    assert b"\r\nContent-Type: text/markdown; charset=utf-8\r\n" in head
    assert b"\r\nRefresh: 7\r\n" in head
    assert body.startswith(b"# Journal of ") and b": prio=err&refresh=7, read " in body.split(b"\n")[0]
    assert b"\n\nhttp://localhost/view.md?prio=err&refresh=7\n" in body, "the URL from the request's Host"


def test_a_view_is_read_no_further_once_its_client_left(served, monkeypatch):
    reading, stopped = threading.Event(), threading.Event()

    def read_on(index, query, start, fields, channels_db, client):
        reading.set()
        deadline = time.monotonic() + 5
        try:
            while time.monotonic() < deadline:
                client.check_presence()
                time.sleep(0.01)
        except ClientLeft:
            stopped.set()
            raise
        raise AssertionError("read on for a client that left")

    monkeypatch.setattr(journal_module, "read_view_window", read_on)
    client = socket.socket(socket.AF_UNIX)
    client.connect(served)
    client.sendall(b"GET /view.md?level=debug HTTP/1.1\r\nHost: localhost\r\n\r\n")
    assert reading.wait(5)
    client.close()
    assert stopped.wait(2)
    assert _get(served, "/view.md?open=manual")[0].startswith(b"HTTP/1.1 200")


@pytest.mark.parametrize("target, line", [
    ("/view.md?prio=err", "\n\nBASE/view.md?prio=err\n"),
    ("/view.md?open=manual", "\n- BASE/view.md?open=census : "),
    ("/view.md?open=channels", "\nIts lines: BASE/view.md?channel=NUMBER . "),
    ("/channel/default/notes", " All its notes: BASE/channel/default/notes . "),
])
def test_the_urls_carry_the_proxys_path_prefix(served, target, line):
    body = _get(served, target, prefix="/journalist/10.10.1.2")[1].decode()
    assert line.replace("BASE", "http://localhost/journalist/10.10.1.2") in body
    assert line.replace("BASE", "http://localhost") in _get(served, target)[1].decode(), "no proxy, no prefix"


def test_a_bad_param_or_one_twice_is_400_naming_it(served):
    head, body = _get(served, "/view.md?prio=loud")
    assert head.startswith(b"HTTP/1.1 400 Bad Request\r\n") and b"prio 'loud'" in body
    head, body = _get(served, "/view.md?prio=err&prio=crit")
    assert head.startswith(b"HTTP/1.1 400 Bad Request\r\n") and b"prio given 2 times" in body


def test_cols_are_read_from_the_journal_and_laid_out_in_their_order(served):
    head, body = _get(served, "/view.md?boot=all&cols=_PID,msg,pid")
    assert head.startswith(b"HTTP/1.1 200 OK\r\n")
    rows = [row.split("\t") for row in body.decode().split("\n\n")[-1].removesuffix("\n").split("\n")]
    assert rows[0] == ["_PID", "msg", "pid"] and len(rows) > 1
    assert all(len(row) == 3 and row[0] == row[2] for row in rows[1:]), "the journal's field beside the view's own"


def test_the_open_pages_are_served_with_the_censuss_counts(served):
    head, body = _get(served, "/view.md?open=manual&refresh=5")
    assert head.startswith(b"HTTP/1.1 200 OK\r\n") and b"\r\nRefresh: 5\r\n" in head
    assert body.decode() == render_manual("http://localhost/view.md")
    head, body = _get(served, "/view.md?open=census")
    assert head.startswith(b"HTTP/1.1 200 OK\r\n") and body.startswith(b"# Census of the journal of ")
    head, body = _get(served, "/view.md?open=else")
    assert head.startswith(b"HTTP/1.1 400") and b"manual, census" in body


@pytest.mark.parametrize("target", ["/", "/journal.html", "/?channel=1"])
def test_the_index_page_has_the_whole_manual_as_text(served, target):
    head, body = _get(served, target, prefix="/journalist/10.10.1.2")
    assert head.startswith(b"HTTP/1.1 200 OK\r\n") and b"\r\nContent-Type: text/html; charset=utf-8\r\n" in head
    page = body.decode()
    text = re.search(r'<pre id="manual" hidden>(.*?)</pre>', page, re.S)[1]
    manual = render_manual("http://localhost/journalist/10.10.1.2/view.md")
    assert html.unescape(text) == manual, "as a browser or a converter reads it"
    assert "view.md?pick=unit:sshd.service&cols=" in text, "as the source has it: a URL to copy"
    [version] = set(re.findall(r"files/([^/]+)/", page.replace(text, "")))
    assert page.replace(text, "").replace(f"files/{version}/", "files/current/") == (PAGE_ROOT / "journal.html").read_text()


@pytest.mark.parametrize("target, view", [
    ("/", "view.md"),
    ("/?channel=1&q=a+b&q=c", "view.md?channel=1&q=a+b&q=c"),
    ("/?q=%3E%0D%0AX-Bad:1", "view.md?q=%3E%0D%0AX-Bad%3A1"),
])
def test_the_page_names_its_text_twin_in_a_header(served, target, view):
    head, _ = _get(served, target, method="HEAD")
    [link] = [line for line in head.decode().split("\r\n") if line.startswith("Link: ")]
    assert link.startswith(f'Link: <{view}>; rel="alternate"; type="text/markdown", <view.md?open=manual>; ')
    assert "\r\nX-Bad" not in head.decode()


def test_the_page_starts_with_its_text_api(served):
    page = _get(served, "/")[1].decode()
    assert "view.md?open=manual" in page[:400], "the first lines of a cut fetch"
    body = page.split("<body", 1)[1]
    assert body.index('<p id="for_agents">') < body.index("<pre") and 'id="for_agents" hidden' not in body


def test_the_page_names_files_the_browser_keeps_for_good(served):
    """And carries the debug cookie: once the browser has the files, no reply of theirs brings it."""
    head, body = _get(served, "/")
    assert b"\r\nSet-Cookie: gannet.debug=" in head and b"\r\nCache-Control: no-cache\r\n" in head
    [sheet] = re.findall(r'<link rel="stylesheet" href="(files/[^"]+/main.css)"', body.decode())
    assert sheet != "files/current/main.css"
    head, body = _get(served, f"/{sheet}")
    assert b"immutable" in head and body == (PAGE_ROOT / "main.css").read_bytes()


@pytest.mark.skipif(not WORKFLOW_TEMPLATE.is_file(), reason="a public release has no template")
def test_the_agents_page_shows_an_approval_as_soon_as_it_is_posted(served):
    note = f"title=Fix&body=The+disk+is+full.&state=waiting&choice=Clean+it&choice=Add+%3Cb%3E+disk{_WRITER}"
    head, body = _get(served, "/channel/1/note", "POST", note)
    assert head.startswith(b"HTTP/1.1 200 OK\r\n") and b"## Note 1: Fix [waiting]\n" in body
    head, body = _get(served, "/AgentWorkflow.md")
    assert head.startswith(b"HTTP/1.1 200 OK\r\n") and b"\r\nContent-Type: text/markdown; charset=utf-8\r\n" in head
    assert b"note 1 [waiting] Fix: The disk is full." in body and b"\n| 1 | errors or systemd | 1 |" not in body

    head, _ = _get(served, "/channel/1/note/1/state", "POST", "state=approved")
    assert head.startswith(b"HTTP/1.1 400"), "no writer"
    head, _ = _get(served, "/channel/1/note/1/state", "POST", f"state=approved&position=2{_WRITER}", origin="http://else")
    assert head.startswith(b"HTTP/1.1 403")
    head, _ = _get(served, "/channel/1/note/1/state", "POST", f"state=approved&position=2{_WRITER}")
    assert head.startswith(b"HTTP/1.1 200 OK\r\n")
    _, body = _get(served, "/AgentWorkflow.md")
    assert b"\n| 1 | errors or systemd | 1 |" in body and b"http://localhost/channel/1/notes" in body
    assert b"the owner's choice: 2. Add <b> disk\n" in body and b"| 2. Add <b> disk |\n" in body
    assert b"\n1. Clean it\n2. Add <b> disk [chosen by the owner]\n" in _get(served, "/channel/1/note/1")[1]


@pytest.mark.skipif(not WORKFLOW_TEMPLATE.is_file(), reason="a public release has no template")
def test_the_agents_page_is_the_owners_template_until_its_reset(served):
    channels = ChannelsDB()
    with channels.writing() as db:
        db.add_workflow_template(WorkflowTemplate("Mine", "Obey {{ base }}: {{ briefs | length }}"))
    head, body = _get(served, "/AgentWorkflow.md")
    assert head.startswith(b"HTTP/1.1 200 OK\r\n") and body.startswith(b"# The mode: proactive") and body.endswith(b"\n\nObey http://localhost: 1")
    with channels.writing() as db:
        db.add_workflow_prefixes(WorkflowPrefixes("", "Ask at {{ base }}", "asking"))
    assert _get(served, "/AgentWorkflow.md")[1] == b"Ask at http://localhost\nObey http://localhost: 1"
    with channels.writing() as db:
        db.add_workflow_template(WorkflowTemplate("Old", "{{ gone }}"))
    head, body = _get(served, "/AgentWorkflow.md")
    assert head.startswith(b"HTTP/1.1 400") and b"'Old', line 1" in body
    with channels.writing() as db:
        db.reset_workflow_template()
    assert _get(served, "/AgentWorkflow.md")[1].startswith(b"Ask at http://localhost\n# Agent workflow")


@pytest.mark.parametrize("origin, foreign", [("", False), ("http://localhost", False), ("http://else", True)])
def test_a_page_of_another_site_gets_no_session(served, origin, foreign):
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(30)
    client.connect(served)
    client.sendall((
        "GET /ws/journal HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n{f'Origin: {origin}' + chr(13) + chr(10) if origin else ''}\r\n"
    ).encode())
    response = b""
    while b"a page of another site: http://else" not in response and b"<selector" not in response:
        chunk = client.recv(65536)
        assert chunk, response
        response += chunk
    client.close()
    assert (b"a page of another site" in response) == foreign and (b"<selector" in response) != foreign


def test_head_has_no_body_and_another_path_is_a_file(served):
    head, body = _get(served, "/view.md?prio=err", method="HEAD")
    assert head.startswith(b"HTTP/1.1 200 OK\r\n") and body == b""
    head, _ = _get(served, "/nothing.css")
    assert head.startswith(b"HTTP/1.1 404")


def test_a_channel_is_shown_with_its_rules_and_columns_and_the_url_narrows_it(served):
    head, body = _get(served, "/view.md?channel=1")
    text = body.decode()
    assert head.startswith(b"HTTP/1.1 200 OK\r\n")
    assert "Channel 1: errors or systemd. Level: top-priority, not checked" in text
    assert "\n- prio=err\n- pick=ident%3Asystemd\n" in text
    rows = [row.split("\t") for row in text.split("\n\n")[-1].removesuffix("\n").split("\n")]
    assert rows[0] == ["prio", "ident", "msg"] and len(rows) > 1
    assert all(prio in ("emerg", "alert", "crit", "err") or ident == "systemd" for prio, ident, _ in rows[1:])

    _, body = _get(served, "/view.md?channel=1&exclude=ident%3Asystemd&cols=ident")
    assert "systemd" not in body.decode().split("\n\n")[-1].split("\n")


def test_a_channel_that_is_none_is_400(served):
    head, body = _get(served, "/view.md?channel=99")
    assert head.startswith(b"HTTP/1.1 400") and b"no channel 99" in body


def test_a_post_makes_a_channel_a_second_its_or_rule_and_the_list_shows_both(served):
    form = "title=Kernel+errors&level=low-priority&mark_sorted=yes&boot=all&since=-10m&prio=err&pick=ident:kernel"
    head, body = _get(served, "/channel", "POST", form)
    text = body.decode()
    assert head.startswith(b"HTTP/1.1 200 OK\r\n") and text.startswith("# Channel 2: Kernel errors\n")
    assert "Level: low-priority, not checked by the owner yet, marks its lines sorted" in text and "- prio=err&pick=ident%3Akernel\n" in text

    head, body = _get(served, "/channel/2/rule?q=oom", "POST")
    assert head.startswith(b"HTTP/1.1 200 OK\r\n") and b"\n- q=oom\n" in body
    _, body = _get(served, "/view.md?open=channels")
    rows = [row.split("\t") for row in body.decode().split("\n") if "\t" in row]
    assert rows[0] == ["channel", "level", "new", "day", "total", "last", "mark_sorted", "checked", "title", "rules", "notes", "status"]
    assert [(row[0], row[1], row[8]) for row in rows[1:]] == [("1", "top-priority", "errors or systemd"), ("2", "low-priority", "Kernel errors")]
    assert [row[6] for row in rows[1:]] == ["no", "yes"]
    assert rows[2][9] == "prio=err&pick=ident%3Akernel OR q=oom"


@pytest.mark.parametrize("target, form, names", [
    ("/channel", "title=x&level=loud&q=a", b"top-priority, low-priority, no-priority, noise"),
    ("/channel", "title=x&level=noise", b"no term"),
    ("/channel", "title=x&level=noise&q=a&colour=red", b"colour"),
    ("/channel", "level=noise&q=a", b"title"),
    ("/channel", "title=x&level=noise&q=a&mark_sorted=maybe", b"mark_sorted 'maybe'"),
    ("/channel", "title=errors+or+systemd&level=noise&q=a", b"channel 1 has the title"),
    ("/channel/99/rule", "q=a", b"no channel 99"),
    ("/channel/x/rule", "q=a", b"not a channel's number"),
    ("/channel?q=a", "title=x", b"one of the two"),
])
def test_a_bad_post_is_400_naming_it_and_adds_nothing(served, target, form, names):
    head, body = _get(served, target, "POST", form)
    assert head.startswith(b"HTTP/1.1 400") and names in body
    assert b"\n2\t" not in _get(served, "/view.md?open=channels")[1]


def test_a_page_of_another_site_cannot_post_our_own_can(served):
    form = "title=x&level=noise&since=-10m&q=no+such+line+7f3a9c"
    assert _get(served, "/channel", "POST", form, "http://evil.example")[0].startswith(b"HTTP/1.1 403")
    assert _get(served, "/channel", "POST", form, "null")[0].startswith(b"HTTP/1.1 403")
    assert _get(served, "/channel", "POST", form, "http://localhost")[0].startswith(b"HTTP/1.1 200")


def test_a_note_is_posted_read_changed_and_deleted(served):
    head, body = _get(served, "/channel/1/note", "POST", "title=Disk+%26+cable&body=line+one%0A%0Aa+%2B+b%09%C3%A9" + _WRITER)
    assert head.startswith(b"HTTP/1.1 200 OK\r\n") and "## Note 1: Disk & cable\n" in body.decode()
    assert body.decode().endswith("Z, user oleg, host stem, ip , model opus, session s-1\n\nline one\n\na + b\té\n"), "the text as it was posted"
    assert _get(served, "/channel/1/note/1")[1] == body
    _get(served, "/channel/1/note", "POST", "title=second&body=x" + _WRITER)
    text = _get(served, "/channel/1/notes")[1].decode()
    assert text.index("Note 2: second") < text.index("Note 1: Disk"), "the newest first"

    _, body = _get(served, "/channel/1/note/1", "POST", "title=The+cable&body=replaced" + _WRITER)
    assert "## Note 1: The cable\n" in body.decode() and "line one" not in body.decode()
    text = _get(served, "/view.md?channel=1")[1].decode()
    assert "http://localhost/channel/1/notes" in text and text.index(": The cable\n") < text.index(": second\n") < text.index("Not applied:")
    rows = [row.split("\t") for row in _get(served, "/view.md?open=channels")[1].decode().split("\n") if "\t" in row]
    assert rows[1][0] == "1" and rows[1][-2] == "2"

    head, body = _get(served, "/channel/1/note/1?" + _WRITER[1:], "DELETE")
    assert head.startswith(b"HTTP/1.1 200") and b"Note 2" in body and b"Note 1:" not in body
    assert _get(served, "/channel/1/note/1")[0].startswith(b"HTTP/1.1 400")
    _get(served, "/channel/1/note/2?" + _WRITER[1:], "DELETE")
    assert _get(served, "/channel/1/notes")[1].endswith(b"\nNo notes.\n")
    assert b"Notes on this channel" not in _get(served, "/view.md?channel=1")[1]


def test_a_note_names_its_last_writer_and_the_ip_the_proxy_saw(served):
    _get(served, "/channel/1/note", "POST", "title=t&body=b" + _WRITER, client_ip="10.73.0.5")
    text = _get(served, "/channel/1/notes")[1].decode()
    assert "Z, user oleg, host stem, ip 10.73.0.5, model opus, session s-1\n" in text

    _get(served, "/channel/1/note/1", "POST", "title=t&body=b&user=ann&host=vps&model=human&session=none", client_ip="10.73.0.9")
    text = _get(served, "/channel/1/notes")[1].decode()
    assert "Z, user ann, host vps, ip 10.73.0.9, model human, session none\n" in text and "oleg" not in text


def test_the_history_has_every_writing_with_its_writer_after_the_delete_too(served):
    _get(served, "/channel/1/note", "POST", "title=first&body=one" + _WRITER, client_ip="10.73.0.5")
    _get(served, "/channel/1/note/1", "POST", "title=second&body=two&user=ann&host=vps&model=human&session=none", client_ip="10.73.0.9")
    _get(served, "/channel/1/note/1?user=bob&host=lab&model=sonnet&session=s-3", "DELETE", client_ip="10.73.0.7")
    _get(served, "/channel/default/note", "POST", "title=elsewhere&body=x" + _WRITER)

    text = _get(served, "/channel/1/history")[1].decode()
    writings = [writing.split("\n") for writing in text.split("\n## ")[1:]]
    assert [(title, line.split("Z, ")[1], body) for title, _, line, _, body, *_ in writings] == [
        ("Note 1, delete: second", "user bob, host lab, ip 10.73.0.7, model sonnet, session s-3", "two"),
        ("Note 1, update: second", "user ann, host vps, ip 10.73.0.9, model human, session none", "two"),
        ("Note 1, create: first", "user oleg, host stem, ip 10.73.0.5, model opus, session s-1", "one"),
    ]
    assert _get(served, "/channel/unsorted/history")[1].endswith(b"\nNo writings.\n")


def test_a_built_in_channel_takes_notes_by_its_name(served):
    assert b"# Notes on channel default: " in _get(served, "/channel/default/note", "POST", "title=t&body=b" + _WRITER)[1]
    assert b"/channel/default/notes" in _get(served, "/view.md")[1]
    assert b"No notes." in _get(served, "/channel/unsorted/notes")[1]


@pytest.mark.parametrize("target, method, form, names", [
    ("/channel/99/note", "POST", "title=t&body=b" + _WRITER, b"no channel 99"),
    ("/channel/99/notes", "GET", "", b"no channel 99"),
    ("/channel/loud/notes", "GET", "", b"channel 'loud' is not a number"),
    ("/channel/1/note", "POST", "title=t", b"note body"),
    ("/channel/1/note", "POST", "body=b", b"note title"),
    ("/channel/1/note", "POST", "title=t&body=b&text=c", b"text"),
    ("/channel/1/note", "POST", "title=t&body=b&host=h&model=m&session=s", b"note user"),
    ("/channel/1/note", "POST", "title=t&body=b&user=u&model=m&session=s", b"note host"),
    ("/channel/1/note", "POST", "title=t&body=b&user=u&host=h&session=s", b"note model"),
    ("/channel/1/note", "POST", "title=t&body=b&user=u&host=h&model=m", b"note session"),
    ("/channel/1/note", "POST", "title=t&body=b&ip=1.2.3.4" + _WRITER, b"ip"),
    ("/channel/1/note/1", "POST", "title=t&body=b", b"note user"),
    ("/channel/1/note", "POST", "title=t&body=b&state=waiting" + _WRITER, b"1 to 5 choice="),
    ("/channel/1/note/1/state", "POST", "state=approved" + _WRITER, b"takes position="),
    ("/channel/default/note/1", "POST", "title=t&body=b" + _WRITER, b"channel default has no note 1"),
    ("/channel/default/note/1?" + _WRITER[1:], "DELETE", "", b"channel default has no note 1"),
    ("/channel/1/note/x?" + _WRITER[1:], "DELETE", "", b"not a note's number"),
    ("/channel/1/note/1", "DELETE", "", b"note user"),
    ("/channel/1/note/1?user=u&host=h&model=m", "DELETE", "", b"note session"),
    ("/channel/1/note/1?title=t" + _WRITER, "DELETE", "", b"title"),
    ("/channel/99/history", "GET", "", b"no channel 99"),
])
def test_a_bad_note_request_is_400_naming_it_and_changes_nothing(served, target, method, form, names):
    _get(served, "/channel/1/note", "POST", "title=mine&body=kept+whole" + _WRITER)
    head, body = _get(served, target, method, form)
    assert head.startswith(b"HTTP/1.1 400") and names in body
    text = _get(served, "/channel/1/notes")[1]
    assert text.count(b"## Note ") == 1 and b"kept whole" in text


@pytest.mark.parametrize("target, method", [("/channel/1/note", "POST"), ("/channel/1/note/1", "POST"), ("/channel/1/note/1", "DELETE")])
def test_a_page_of_another_site_cannot_touch_the_notes(served, target, method):
    _get(served, "/channel/1/note", "POST", "title=mine&body=whole" + _WRITER)
    assert _get(served, target, method, "title=t&body=b", "http://evil.example")[0].startswith(b"HTTP/1.1 403")
    assert _get(served, "/channel/1/notes")[1].count(b"## Note ") == 1


def test_the_manual_gives_the_notes_requests_and_form(served):
    text = _get(served, "/view.md?open=manual")[1].decode()
    section = text.split("\n## Notes on a channel")[1].split("\n## ")[0]
    for request in ("POST http://localhost/channel/CHANNEL/note", "GET http://localhost/channel/CHANNEL/notes", "DELETE http://localhost/channel/CHANNEL/note/ID", "GET http://localhost/channel/CHANNEL/history"):
        assert f" | {request} | " in section
    assert all(f"\n- `{name}=` " in section for name in ("title", "body", "user", "host", "model", "session"))


def test_a_marker_is_posted_and_shown_a_bad_one_refused(served):
    head, body = _get(served, "/channel/1/marker", "POST", "level=err&q=it+failed")
    assert head.startswith(b"HTTP/1.1 200") and b"\n- err: q=it+failed\n" in body
    assert b"\n- err: q=it+failed\n" in _get(served, "/view.md?channel=1")[1]
    for target, form, names in (
        ("/channel/1/marker", "level=loud&q=a", b"marker level 'loud'"),
        ("/channel/1/marker", "level=err", b"no term"),
        ("/channel/9/marker", "level=err&q=a", b"no channel 9"),
    ):
        head, body = _get(served, target, "POST", form)
        assert head.startswith(b"HTTP/1.1 400") and names in body
    assert _get(served, "/channel/1/marker", "POST", "level=err&q=a", "http://evil.example")[0].startswith(b"HTTP/1.1 403")


def _open_page(sock_path: str) -> socket.socket:
    """A browser's page, once the server has sent its first frame."""
    ws = wsproto.WSConnection(wsproto.ConnectionType.CLIENT)
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(30)
    client.connect(sock_path)
    client.sendall(ws.send(wse.Request(host="localhost", target="/")))
    while chunk := client.recv(65536):
        ws.receive_data(chunk)
        for event in ws.events():
            match event:
                case wse.AcceptConnection():
                    client.sendall(ws.send(wse.TextMessage(data='<hello width="1600" height="900" tz="UTC"/>')))
                case wse.TextMessage():
                    return client
    raise AssertionError("closed before its first frame")


@pytest.fixture
def journal_process(tmp_path):
    """(journal.py as a process of its own, its socket, its log), under an --app-name of its own: its
    locks are not another Journalist's."""
    app_name = f"stoptest{os.getpid()}"
    sock_path, log_path = str(tmp_path / "journal.sock"), tmp_path / "log"
    env = {**os.environ, "XDG_STATE_HOME": str(tmp_path), "PYTHONUNBUFFERED": "1"}
    app = Path(__file__).parent
    (tmp_path / "journalist").mkdir()
    subprocess.run([sys.executable, "-m", "journalist.channels"], cwd=app, env=env, check=True, capture_output=True)
    with open(log_path, "w") as log:
        server = subprocess.Popen(
            [sys.executable, "journal.py", "--sock", sock_path, "--app-name", app_name, "--ram-search", "off"],
            cwd=app,
            env=env,
            stdout=log,
            stderr=log
        )
    try:
        _wait_log(server, log_path, "WSServer running on")
        assert int(Path(ipc.LOCK_DIR, f"{app_name}.journal-source.lock").read_text()) == server.pid
        yield server, sock_path, log_path
    finally:
        server.kill()
        server.wait()
        for label in ("journal", "journal-source", "journal-census"):
            queue = f"/{app_name}.thread.{label}"  # a forced exit leaves them
            if os.path.exists("/dev/mqueue" + queue):
                mqueue.unlink_message_queue(queue)


def _wait_log(server: subprocess.Popen, log_path: Path, text: str) -> None:
    deadline = time.monotonic() + 30
    while text not in log_path.read_text():
        assert server.poll() is None and time.monotonic() < deadline, log_path.read_text()[-3000:]
        time.sleep(0.02)


@pytest.mark.parametrize("signals", [("SIGINT",), ("SIGTERM", "SIGTERM"), ("SIGINT", "SIGTERM"), ("SIGTERM", "SIGINT")], ids="+".join)
def test_stop_signals_with_pages_open_end_it_clean(journal_process, signals):
    server, sock_path, log_path = journal_process
    pages = [_open_page(sock_path) for _ in range(4)]
    for name in signals:
        server.send_signal(signal.Signals[name])
        time.sleep(0.002)  # two at once are one: the kernel keeps no second pending
    code = server.wait(30)
    for page in pages:
        page.close()
    text = log_path.read_text()
    assert code == 0 and "crashed" not in text and "Traceback" not in text, text[-3000:]
    assert all(f"{name}: stopping: " in text for name in signals)
    _, ends = text.splitlines()[-1].split("stopped clean: ")
    assert set(ends.split(", ")) == set(signals), "pending together: two of a kind are one, two kinds come by number"


def test_the_first_ctrl_c_says_what_it_waits_for_the_second_forces(journal_process):
    """The drain waits for a search over the whole journal: one that takes a second at the least."""
    server, sock_path, log_path = journal_process
    page = _open_page(sock_path)
    searcher = socket.socket(socket.AF_UNIX)
    searcher.connect(sock_path)
    searcher.sendall(b"GET /view.md?channel=all&re=1&q=zq.*nothing.*xyz HTTP/1.1\r\nHost: localhost\r\n\r\n")
    time.sleep(0.5)
    server.send_signal(signal.SIGINT)
    _wait_log(server, log_path, "[ ] drain")
    time.sleep(0.5)
    assert server.poll() is None, log_path.read_text()[-3000:]
    sent = time.monotonic()
    server.send_signal(signal.SIGINT)
    assert server.wait(5) == 130 and time.monotonic() - sent < 1
    page.close()
    searcher.close()
    text = log_path.read_text()
    assert "view_md.py" in text or "source.py" in text, "the search it waits for is named"
    assert "SIGINT: stopping: " in text and "Ctrl+C again forces the exit" in text
    assert "forced exit, not waited for: " in text.splitlines()[-1] and "stopped clean" not in text
