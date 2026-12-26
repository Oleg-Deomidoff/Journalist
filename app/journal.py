#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""journal.py — journalist standalone: the local journal in the browser, at /journal.html.

THREADS  journal-source  JournalSource, every ScrollNinja's Reader
         journal-census  JournalCensus, the pickers' line counts
         journal         JournalWSServer, every browser session's Screen
SESSION  one Journalist per browser connection, focused for the keys.
IPC      queues and locks under --app-name, "journalist" unless overridden.
FRAMES   on dirty: every Screen.commit wakes the session, which sends the frame
         at once unless the last one is still being written; the _RETRY_FPS interval
         only retries that backlog. Few updates: no frame waits for a tick.
URL      the page's query string rides on the WebSocket URL: the first view
         (journalist/view_url.py), and the URL the page keeps rewriting.
SERVED   behind a proxy: --sock. Standalone: --port, or the socket systemd hands
         over (journalist.socket), with --static roots for the page itself —
         every connection is peeked, a WebSocket upgrade is a session, GET
         /view.md and POST /channel a route of the server's (FileServer's workers: view_md.py), GET /
         the page with the manual's text in it, any other request a file.
         --idle-exit: no connection that long, exit; systemd starts it again
         on the next request.
START    refused when Journalist cannot work: the request gets the reason (start_failure.py), the
         process exits with the traceback.
STOP     SIGTERM, or SIGINT (Ctrl+C, a second instance taking the locks), drains (WSServer's Drain):
         sessions exit, source, census and workers flush, then the threads stop. One Drain, however
         many signals; the log says what it waits for. "stopped clean: <signals>" is logged once
         every thread has ended. A second SIGINT forces the exit, code 130.
INBOUND  <hello> <key> <focus> <click>#id/path, <line_pick mode= field= value=>#id,
         <pick choice=>#id/path, <value v=>#id/path, <search text= literal=>#id, <jump at=>#id, and relay frames
         "<com id>\\tviewport\\t<rows>" / "<com id>\\tscroll\\t<rows>\\t<seq>".
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import sys
import threading
import time
from contextlib import ExitStack
from functools import partial
from itertools import count
from pathlib import Path
from typing import Iterator
from urllib.parse import urlencode, urlsplit

import wsproto.events as wse
from gannet.linux.systemd import listen_fds

from gannet import ipc
from gannet.check import StateContext
from gannet.db.db import release_all_databases
from gannet.io_types import IOCrash, IOStop, StateExit
from gannet.thread import crash_on_thread_death
from gannet.utils import shutdown_view
from gannet.utils.logger.setup import configure_logs_setup_parser
from gannet.vdom.keyboard import Keyboard
from gannet.vdom.screen import Screen
from gannet.vdom.server.page_session import relay
from gannet.vdom.server.scroll_ninja import Scroll, Viewport
from gannet.vdom.vdom import VDOM
from gannet.websocket import WSConnection
from gannet.vfs.namespace import Namespace
from gannet.websocket.file_reply import HTML_CONTENT_TYPE, BadRequest, FileServer, Forbidden, MissingFile, Page, PageReplyIOFiber, PageRequest, Routes
from gannet.websocket.files_version import FilesVersion
from gannet.websocket.server import Drain
from gannet.websocket.request_peek import Peeked, RequestPeekIOFiber
from gannet.websocket.static_reply import StaticReplyIOFiber, compose_debug_cookie
from journalist.app_version import compose_version_line
from journalist.census import JournalCensus, SetChannels, SetNoteCounts
from journalist.channels import ChannelNote, ChannelSettings, ChannelsDB, ChannelsDBReading, ChannelsDBWriting, NoteWriter, WorkflowPrefixes, WorkflowTemplate
from journalist.channels_md import is_foreign_origin, is_foreign_post, read_new_channel, read_post_params, render_channel_summary, render_channels
from journalist.journalist import Journalist, Jump, PageAddress, Pick, Search
from journalist.load import check_journal_access, read_journal_files, read_last_time
from journalist.notes_md import WRITER_PARAMS, list_note_titles, read_choice_position, read_note_channel, read_note_number, read_note_state, read_note_text, read_note_writer, render_note_history, render_notes
from journalist.view_md import VIEW_COLUMNS, list_channel_notes, list_param_notes, list_params_compact, read_page_address, read_view_window, render_markdown, split_columns, split_fields, split_help, split_open, split_refresh
from journalist.open_md import OPEN_PAGE_NAMES, describe_count_state, render_census, render_manual
from journalist.view_url import from_params, marker_from_params, read_single_param, rule_from_params
from journalist.start_failure import describe_start_failure, serve_start_failure
from journalist.workflow_md import (
    WORKFLOW_TEMPLATE,
    BadWorkflowTemplate,
    choose_workflow_template,
    drop_default_prefixes,
    fill_default_prefixes,
    render_agent_workflow,
)
from journalist.ram_index import SETTING_ENV, RamIndex, plan_budget, read_cgroup_max, read_meminfo, read_ram_choice
from journalist.source import Channel, JournalSource, Marker, Rule

log = logging.getLogger(__name__)

_RETRY_FPS = 20  # the backlog retry rate, not the delivery rate

_RELAY_EVENTS = {
    "viewport": lambda fields: Viewport(*map(int, fields)),
    "scroll": lambda fields: Scroll(*map(int, fields)),
}
_XML_EVENTS = {
    "line_pick": lambda el: Pick(el.get("mode"), el.get("field"), el.get("value")),
    "search": lambda el: Search(el.get("text"), el.get("literal") == "1"),
    "jump": lambda el: Jump(int(el.get("at"))),
    "page_address": lambda el: PageAddress(el.get("query")),
}


class JournalWSServer(FileServer):
    """The UI thread; holds the reader threads; its workers answer the routes."""

    routes = Routes()
    METHODS = ("GET", "HEAD", "POST", "DELETE")

    def __init__(self, source: JournalSource, census: JournalCensus, channels: ChannelsDB, static: tuple[Path, ...], **kwargs):
        self.source = source
        self.census = census
        self.channels: ChannelsDB = channels
        self.static = static
        self.files: FilesVersion = FilesVersion(static)  # as of the last page sent
        super().__init__(Namespace("journalist"), **kwargs)  # no mounts yet

    def read_channel(self, channel_id: int) -> Channel:
        """A channel= number's, of a page's URL or a route's: on the caller's thread."""
        with self.channels.reading() as db:
            return db.read_channel(channel_id)

    @routes.get("/")
    @routes.get("/journal.html")
    def show_index_page(self, request: PageRequest) -> Page | MissingFile:
        """The page, the manual in its hidden <pre>: a program that fetches the address alone has it.
        Link: names the same for one that reads headers alone, relative as the page's own files are.
        & stays bare, so a URL copied from the source works; no static root: a proxy serves the page."""
        pages = [root / "journal.html" for root in self.static]
        path = next(filter(Path.is_file, pages), None)
        if path is None:
            return MissingFile()

        before, slot, after = path.read_text().partition('<pre id="manual" hidden>')
        assert slot, f"{path}: no <pre> for the manual"
        manual = render_manual(self.compose_view_url(request)).replace("<", "&lt;")
        files = self.files = self.files.reread_files()
        page = f"{files.write_page_version(before)}{slot}{manual}{files.write_page_version(after)}"
        view = f"view.md?{urlencode(request.query, doseq=True)}" if request.query else "view.md"
        links = f'<{view}>; rel="alternate"; type="text/markdown", <view.md?open=manual>; rel="service-doc"; type="text/markdown"'
        return Page(HTML_CONTENT_TYPE, page.encode(), {"Cache-Control": "no-cache", "Set-Cookie": compose_debug_cookie(), "Link": links})

    @routes.get("/AgentWorkflow.md")
    def show_agent_workflow(self, request: PageRequest) -> Page | BadRequest | MissingFile:
        """BadRequest: the owner's template rendered at its save, and does not with what the database has now."""
        if not WORKFLOW_TEMPLATE.is_file():
            return MissingFile()
        base = self.compose_view_url(request).removesuffix("/view.md")
        try:
            with self.channels.reading() as db:
                prefixes = fill_default_prefixes(db.read_workflow_prefixes())
                prefix = WorkflowTemplate(WorkflowPrefixes.TITLES[prefixes.active], getattr(prefixes, prefixes.active))
                document = self.render_workflow(db, base, (prefix, choose_workflow_template(db.read_workflow_template())))
        except BadWorkflowTemplate as exc:
            log.error(f"AgentWorkflow.md: {exc}")
            return BadRequest(str(exc))
        return Page("text/markdown; charset=utf-8", document.encode(), {"Cache-Control": "no-cache"})

    def render_workflow(self, db: ChannelsDBReading, base: str, templates: tuple[WorkflowTemplate, ...]) -> str:
        return render_agent_workflow(
            base,
            socket.gethostname(),
            time.time_ns() // 1000,
            self.census.counts.channels,
            db.read_channels(),
            db.read_fix_notes(),
            templates
        )

    def read_workflow_template(self) -> WorkflowTemplate:
        """The one in use, for the settings window."""
        with self.channels.reading() as db:
            return choose_workflow_template(db.read_workflow_template())

    def read_workflow_prefixes(self) -> WorkflowPrefixes:
        """Both texts and which is active, for the settings window."""
        with self.channels.reading() as db:
            return fill_default_prefixes(db.read_workflow_prefixes())

    def save_workflow(self, prefixes: WorkflowPrefixes, template: WorkflowTemplate) -> None:
        """ValueError refuses all of it: a text that does not render is never stored, the one not active either.
        The template is stored only when changed: the default has no row."""
        with self.channels.writing() as db:
            texts = (
                WorkflowTemplate(WorkflowPrefixes.TITLES["proactive"], prefixes.proactive),
                WorkflowTemplate(WorkflowPrefixes.TITLES["asking"], prefixes.asking),
                template
            )
            self.render_workflow(db, "http://localhost", texts)
            if template != choose_workflow_template(db.read_workflow_template()):
                db.add_workflow_template(template)
            db.add_workflow_prefixes(drop_default_prefixes(prefixes))

    def reset_workflow_template(self) -> None:
        with self.channels.writing() as db:
            db.reset_workflow_template()

    @routes.get("/view.md")
    def view_markdown(self, request: PageRequest) -> Page | BadRequest:
        try:
            params, refresh = split_refresh(request.query)
            params, page = split_open(params, OPEN_PAGE_NAMES)
            params, notes = split_help(params)
            params, columns = split_columns(params)
            params, fields = split_fields(params)
            query, start = from_params(params, self.read_channel)
        except ValueError as exc:
            return BadRequest(str(exc))
        url = self.compose_view_url(request)
        headers = {"Refresh": str(refresh)} if refresh else {}
        if page == "manual":
            return Page("text/markdown; charset=utf-8", render_manual(url).encode(), headers)
        if page == "channels":
            with self.channels.reading() as db:
                levels, channels, note_counts = db.read_levels(), db.read_channels(), db.count_notes()
            document = render_channels(url, socket.gethostname(), time.time_ns() // 1000, self.census.counts, levels, channels, note_counts)
            return Page("text/markdown; charset=utf-8", document.encode(), headers)
        if page == "census":
            counts = self.census.counts
            document = render_census(url, socket.gethostname(), time.time_ns() // 1000, counts, describe_count_state(counts))
            return Page("text/markdown; charset=utf-8", document.encode(), headers)

        if not fields:
            columns = columns or query.channel.columns
        journal_columns = tuple(name for name in columns if name not in VIEW_COLUMNS)
        lines = read_view_window(self.source.index, query, start, fields or journal_columns, self.channels, request.client)
        listing = list_param_notes(request.query) if notes else list_params_compact(request.query)
        with self.channels.reading() as db:
            notes_on_channel = db.read_notes(query.channel.id)
        titles = list_note_titles(url.removesuffix("/view.md"), query.channel, notes_on_channel)
        listing = list_channel_notes(query.channel) + titles + listing
        many_machines = len(self.census.counts.machines) > 1
        document = render_markdown(url, socket.gethostname(), time.time_ns() // 1000, request.query, listing, lines, fields, columns, many_machines)
        body = document.encode()
        return Page("text/markdown; charset=utf-8", body, headers)


    @staticmethod
    def compose_view_url(request: PageRequest) -> str:
        """As the reader fetches it: X-Forwarded-Prefix is the path a proxy stripped, none on direct access."""
        scheme = request.headers.get("x-forwarded-proto", "http")
        prefix = request.headers.get("x-forwarded-prefix", "")
        return f"{scheme}://{request.headers['host']}{prefix}/view.md"

    @routes.post("/channel")
    def add_channel(self, request: PageRequest) -> Page | BadRequest | Forbidden:
        if is_foreign_post(request):
            return Forbidden()
        try:
            settings, rule = read_new_channel(read_post_params(request))
            with self.channels.writing() as db:
                channel_id = db.add_channel(settings, (rule,))
                self.post_channels(db)
        except ValueError as exc:
            return BadRequest(str(exc))
        return self.show_channel_summary(request, channel_id)

    @routes.post("/channel/{number}/rule")
    def add_channel_rule(self, request: PageRequest, number: str) -> Page | BadRequest | Forbidden:
        if is_foreign_post(request):
            return Forbidden()
        if not number.isdecimal():
            return BadRequest(f"channel {number!r} is not a channel's number")
        try:
            rule = rule_from_params(read_post_params(request))
            with self.channels.writing() as db:
                db.add_rule(int(number), rule)
                self.post_channels(db)
        except ValueError as exc:
            return BadRequest(str(exc))
        return self.show_channel_summary(request, int(number))

    @routes.post("/channel/{number}/marker")
    def add_channel_marker(self, request: PageRequest, number: str) -> Page | BadRequest | Forbidden:
        if is_foreign_post(request):
            return Forbidden()
        if not number.isdecimal():
            return BadRequest(f"channel {number!r} is not a channel's number")
        try:
            marker = marker_from_params(read_post_params(request))
            with self.channels.writing() as db:
                db.add_marker(int(number), marker)
                self.post_channels(db)
        except ValueError as exc:
            return BadRequest(str(exc))
        return self.show_channel_summary(request, int(number))

    @routes.get("/channel/{name}/notes")
    def show_notes(self, request: PageRequest, name: str) -> Page | BadRequest:
        try:
            with self.channels.reading() as db:
                channel = db.read_channel(read_note_channel(name))
                notes = db.read_notes(channel.id)
        except ValueError as exc:
            return BadRequest(str(exc))
        return self.compose_notes_page(request, channel, notes)

    @routes.get("/channel/{name}/history")
    def show_note_history(self, request: PageRequest, name: str) -> Page | BadRequest:
        try:
            with self.channels.reading() as db:
                channel = db.read_channel(read_note_channel(name))
                writings = db.read_note_writings(channel.id)
        except ValueError as exc:
            return BadRequest(str(exc))
        base = self.compose_view_url(request).removesuffix("/view.md")
        return Page("text/markdown; charset=utf-8", render_note_history(base, channel, writings).encode(), {})

    @routes.get("/channel/{name}/note/{number}")
    def show_note(self, request: PageRequest, name: str, number: str) -> Page | BadRequest:
        try:
            with self.channels.reading() as db:
                channel = db.read_channel(read_note_channel(name))
                note = db.read_note(channel.id, read_note_number(number))
        except ValueError as exc:
            return BadRequest(str(exc))
        return self.compose_notes_page(request, channel, [note])

    @routes.post("/channel/{name}/note")
    def add_note(self, request: PageRequest, name: str) -> Page | BadRequest | Forbidden:
        if is_foreign_post(request):
            return Forbidden()
        try:
            params = dict(read_post_params(request))
            state = read_single_param(params, "state", "")
            params.pop("state", None)
            title, body = read_note_text(params)
            writer = read_note_writer(request, params)
            with self.channels.writing() as db:
                channel = db.read_channel(read_note_channel(name))
                note_id = db.add_note(channel.id, title, body, writer, state, tuple(params.get("choice", ())))
                note = db.read_note(channel.id, note_id)
                self.post_note_counts(db)
        except ValueError as exc:
            return BadRequest(str(exc))
        return self.compose_notes_page(request, channel, [note])

    @routes.post("/channel/{name}/note/{number}")
    def change_note(self, request: PageRequest, name: str, number: str) -> Page | BadRequest | Forbidden:
        if is_foreign_post(request):
            return Forbidden()
        try:
            note_id = read_note_number(number)
            params = read_post_params(request)
            title, body = read_note_text(params)
            writer = read_note_writer(request, params)
            with self.channels.writing() as db:
                channel = db.read_channel(read_note_channel(name))
                db.change_note(channel.id, note_id, title, body, writer, tuple(params.get("choice", ())))
                note = db.read_note(channel.id, note_id)
                self.post_note_counts(db)
        except ValueError as exc:
            return BadRequest(str(exc))
        return self.compose_notes_page(request, channel, [note])

    @routes.post("/channel/{name}/note/{number}/state")
    def change_note_state(self, request: PageRequest, name: str, number: str) -> Page | BadRequest | Forbidden:
        if is_foreign_post(request):
            return Forbidden()
        try:
            note_id = read_note_number(number)
            params = read_post_params(request)
            state = read_note_state(params)
            writer = read_note_writer(request, params)
            with self.channels.writing() as db:
                channel = db.read_channel(read_note_channel(name))
                if state == "approved":
                    db.approve_note(channel.id, note_id, read_choice_position(params), writer)
                else:
                    db.change_note_state(channel.id, note_id, state, tuple(params.get("choice", ())), writer)
                note = db.read_note(channel.id, note_id)
                self.post_note_counts(db)
        except ValueError as exc:
            return BadRequest(str(exc))
        return self.compose_notes_page(request, channel, [note])

    @routes.route("DELETE", "/channel/{name}/note/{number}")
    def delete_note(self, request: PageRequest, name: str, number: str) -> Page | BadRequest | Forbidden:
        if is_foreign_post(request):
            return Forbidden()
        try:
            if unknown := set(request.query) - WRITER_PARAMS:
                raise ValueError(f"note: unknown params {sorted(unknown)}")
            writer = read_note_writer(request, request.query)
            with self.channels.writing() as db:
                channel = db.read_channel(read_note_channel(name))
                db.delete_note(channel.id, read_note_number(number), writer)
                notes = db.read_notes(channel.id)
                self.post_note_counts(db)
        except ValueError as exc:
            return BadRequest(str(exc))
        return self.compose_notes_page(request, channel, notes)

    def compose_notes_page(self, request: PageRequest, channel: Channel, notes: list[ChannelNote]) -> Page:
        base = self.compose_view_url(request).removesuffix("/view.md")
        return Page("text/markdown; charset=utf-8", render_notes(base, channel, notes).encode(), {})

    def post_channels(self, db: ChannelsDBWriting) -> None:
        """To the census, inside the write: two writers' posts come in their writes' order."""
        self.census.post(self, SetChannels(db.read_channels(), db.read_archived_channels()))

    def post_note_counts(self, db: ChannelsDBWriting) -> None:
        """As post_channels, after each write of a note."""
        self.census.post(self, SetNoteCounts(db.count_notes(), db.count_waiting_notes()))

    def show_channel_summary(self, request: PageRequest, channel_id: int) -> Page:
        query, start = from_params({"channel": [str(channel_id)]}, self.read_channel)
        window = read_view_window(self.source.index, query, start, (), self.channels, request.client)
        with self.channels.reading() as db:
            others = tuple(channel for channel in db.read_channels() if channel.id != channel_id)
        document = render_channel_summary(self.compose_view_url(request), query.channel, window, others, len(self.census.counts.machines) > 1)
        return Page("text/markdown; charset=utf-8", document.encode(), {})

    def add_page_channel(self, settings: ChannelSettings, rules: tuple[Rule, ...], markers: tuple[Marker, ...]) -> int:
        """The edit window's, its id."""
        with self.channels.writing() as db:
            channel_id = db.add_channel(settings, rules, checked=True, markers=markers)
            self.post_channels(db)
        return channel_id

    def change_channel(self, channel_id: int, settings: ChannelSettings, rules: tuple[Rule, ...],
                       markers: tuple[Marker, ...]) -> None:
        with self.channels.writing() as db:
            db.change_channel(channel_id, settings, rules, markers)
            self.post_channels(db)

    def move_channel(self, channel_id: int, level_id: str) -> None:
        with self.channels.writing() as db:
            db.move_channel(channel_id, level_id)
            self.post_channels(db)

    def archive_channel(self, channel_id: int) -> None:
        with self.channels.writing() as db:
            db.archive_channel(channel_id)
            self.post_channels(db)

    def restore_channel(self, channel_id: int) -> None:
        """The census goes on counting it from its archive's time."""
        with self.channels.writing() as db:
            archived_us = db.read_channel(channel_id).archived_us
            later_files = [
                file.key
                for file in read_journal_files()
                if read_last_time(file.path) > archived_us
            ]
            db.restore_channel(channel_id, later_files)
            self.post_channels(db)

    def delete_channel(self, channel_id: int) -> None:
        with self.channels.writing() as db:
            db.delete_channel(channel_id)
            self.post_channels(db)
            self.post_note_counts(db)

    def count_channel_notes(self, channel_id: int) -> int:
        with self.channels.reading() as db:
            return db.count_notes().get(channel_id, 0)

    def read_channel_notes(self, channel_id: int) -> list[ChannelNote]:
        with self.channels.reading() as db:
            return db.read_notes(channel_id)

    def store_owner_choice(self, writer: NoteWriter, channel_id: int, note_id: int, read_us: int, position: int, comment: str) -> None:
        """The notes window's: ValueError refuses."""
        with self.channels.writing() as db:
            db.store_owner_choice(channel_id, note_id, read_us, position, comment, writer)
            self.post_note_counts(db)

    def send_note_back(self, writer: NoteWriter, channel_id: int, note_id: int, read_us: int, comment: str) -> None:
        """As store_owner_choice."""
        with self.channels.writing() as db:
            db.send_note_back(channel_id, note_id, read_us, comment, writer)
            self.post_note_counts(db)

    def mark_channel_visit(self, channel_id: int) -> None:
        """The owner has it open in a page, or just had."""
        with self.channels.writing() as db:
            db.mark_channel_visit(channel_id)
            self.post_channels(db)


class JournalSession(StateContext):
    """Per connection: a Screen with one Journalist."""

    def __init__(self, poller: JournalWSServer, client_socket: socket.socket, addr: tuple, parent=None):
        super().__init__(poller.thread_state, "JournalSession", self.serve_connection(poller, client_socket, addr, parent))

    def serve_connection(self, poller: JournalWSServer, client_socket: socket.socket, addr: tuple, parent: object):
        with RequestPeekIOFiber(poller, client_socket, self):
            match (yield "PEEKING"):
                case RequestPeekIOFiber(), Peeked(target, upgrade):
                    pass
                case RequestPeekIOFiber(), IOStop() as stop:
                    log.debug(f"{addr} {stop}")
                    return
                case pair:
                    raise AssertionError(f"PEEKING: {pair!r}")
        path = urlsplit(target).path
        if not upgrade and (path in ("/", "/journal.html", "/view.md", "/AgentWorkflow.md", "/channel") or path.startswith("/channel/")):
            with PageReplyIOFiber(poller, client_socket, addr, parent=self):
                match (yield "ROUTE"):
                    case PageReplyIOFiber(), IOStop() as stop:
                        log.debug(f"{addr} {stop}")
                    case PageReplyIOFiber(), IOCrash() as crash:
                        raise crash
                    case pair:
                        raise AssertionError(f"ROUTE: {pair!r}")
            return
        if not upgrade:
            with StaticReplyIOFiber(poller, client_socket, poller.static, "journal.html", self, poller.files):
                match (yield "STATIC"):
                    case StaticReplyIOFiber(), IOStop() as stop:
                        log.debug(f"{addr} {stop}")
                    case pair:
                        raise AssertionError(f"STATIC: {pair!r}")
            return
        with WSConnection(poller, client_socket, addr, self) as ws_conn:
            self.checkpoint("WS_STARTING")
            match (yield "WS_STARTING"):
                case WSConnection(), wse.Request():
                    pass
                case WSConnection(), StateExit() as end:
                    log.debug(f"{addr} {end}")
                    return
                case pair:
                    raise AssertionError(f"WS_STARTING: {pair!r}")
            headers = {name.decode().lower(): value.decode() for name, value in ws_conn.request.extra_headers}
            headers["host"] = ws_conn.request.host
            if is_foreign_origin(headers):
                yield from self.close_page_session(ws_conn, addr, f"a page of another site: {headers['origin']}")
                return

            screen = Screen(b'<screen id="inbrowser">')
            Keyboard(screen, poller)
            app = VDOM(b'<app id="journal">')
            screen.vdom.append_child(app)
            try:
                query, start, dashboard = read_page_address(urlsplit(ws_conn.request.target).query, poller.read_channel)
            except ValueError as exc:
                yield from self.close_page_session(ws_conn, addr, str(exc))
                return
            # no login: the page's reader is the owner, known by the address alone
            peer = addr[0] if isinstance(addr, tuple) else str(addr)
            client_ip = headers.get("x-forwarded-for", peer).split(",")[0].strip()
            owner = NoteWriter(user="owner", host=client_ip or "local", model="human", session="page", ip=client_ip)
            with poller.channels.reading() as db:
                levels = tuple(db.read_levels())
            with Journalist(
                screen,
                poller.source,
                poller.census,
                poller,
                query,
                start,
                dashboard,
                levels,
                poller.read_channel,
                poller.mark_channel_visit,
                poller.add_page_channel,
                poller.change_channel,
                poller.move_channel,
                poller.archive_channel,
                poller.restore_channel,
                poller.delete_channel,
                poller.count_channel_notes,
                poller.read_channel_notes,
                partial(poller.store_owner_choice, owner),
                partial(poller.send_note_back, owner),
                poller.read_workflow_template,
                poller.read_workflow_prefixes,
                poller.save_workflow,
                poller.reset_workflow_template,
                parent_vdom=app
            ) as journalist:
                screen.keyboard.focus(journalist)
                yield from self.relay_session(poller, screen, ws_conn, addr)

    def close_page_session(self, ws_conn: WSConnection, addr: tuple, reason: str):
        """A bad page URL, or another site's page: closed 1008 with the reason, which the page shows;
        held until the browser's close reply, so the frame is not lost unsent."""
        ws_conn.send_close(1008, reason[:120])
        while True:
            match (yield "REFUSED"):
                case WSConnection(), StateExit():
                    log.info(f"{addr} refused: {reason}")
                    return
                case pair:
                    log.debug(f"REFUSED: ignored {pair=}")

    def relay_session(self, poller: JournalWSServer, screen: Screen, ws_conn: WSConnection, addr: tuple):
        ended = yield from relay(poller, self, screen, ws_conn, fps=_RETRY_FPS, xml_events=_XML_EVENTS, relay_events=_RELAY_EVENTS)
        log.debug(f"{addr} connection ended: {ended}")


def describe_busy_threads() -> str:
    """What each thread is inside right now; a loop that waits for events is idle."""
    places = {
        thread.name: shutdown_view.where(thread)
        for thread in threading.enumerate()
        if thread is not threading.main_thread()
    }
    busy = [f"{name} {place}" for name, place in places.items() if "epoll_round" not in place]
    return "; ".join(busy) or "every thread idle"


def main() -> None:
    ap = argparse.ArgumentParser(description="journalist: the local journal in the browser")
    ap.add_argument("--label", default="journal")
    ap.add_argument("--sock", default=None)
    ap.add_argument("--port", type=int, default=None, help="listen on 127.0.0.1:PORT instead of --sock")
    ap.add_argument("--static", type=Path, action="append", default=[], help="a root of the page's files, first match wins")
    ap.add_argument("--idle-exit", type=float, default=None, help="exit after this many seconds with no connection")
    ap.add_argument(
        "--ram-search",
        default=os.environ.get(SETTING_ENV, "auto"),
        help=f"auto (the default; off on a small machine), off, or MiB to hold the journal's messages in for search; env {SETTING_ENV}"
    )
    ap.add_argument("--app-name", default="journalist", help="POSIX IPC namespace of this process")
    with configure_logs_setup_parser(ap):
        args = ap.parse_args()

    assert args.app_name and "/" not in args.app_name, f"not a POSIX IPC name part: {args.app_name!r}"
    ipc.IPC_PREFIX = args.app_name.lower()
    inherited = listen_fds()
    assert len(inherited) <= 1, f"journalist.socket hands over one socket, got fds {inherited}"
    if inherited:
        listen = dict(listen_sock=socket.socket(fileno=inherited[0]))
    elif args.port:
        listen = dict(host="127.0.0.1", port=args.port)
    else:
        listen = dict(path=args.sock or f".run/{args.label}.sock")
    log.info(f"listening on {listen}")
    log.info(f"Journalist: {compose_version_line()}")
    gil = "on" if getattr(sys, "_is_gil_enabled", lambda: True)() else "off"
    log.info(f"Python {sys.version.split()[0]}, GIL {gil}")
    budget = plan_budget(args.ram_search, read_meminfo(), read_cgroup_max())
    log.info(f"RAM search: {budget.why}")
    deaths: list[threading.ExceptHookArgs] = []  # of threads, until every one is up
    threading.excepthook = deaths.append
    with ExitStack() as threads:
        try:
            check_journal_access()
            channels = ChannelsDB()
            channels.check_as_writer()
            with channels.writing() as db:
                if not db.has_channel_title(db.POOR_LOGGING_TITLE):
                    db.add_poor_logging_channel()
            index = RamIndex(budget, enabled=read_ram_choice())
            source = threads.enter_context(JournalSource(index=index, channels_db=channels))
            census = threads.enter_context(JournalCensus(index=index, channels_db=channels))
            ui = threads.enter_context(
                JournalWSServer(
                    source,
                    census,
                    channels,
                    tuple(args.static),
                    label=args.label,
                    conn_class=JournalSession,
                    idle_s=args.idle_exit,
                    **listen
                )
            )
            threading.excepthook = crash_on_thread_death
            for death in deaths:
                raise death.exc_value
        except Exception as exc:
            reason = describe_start_failure(exc)
            log.critical(f"Journalist did not start: {reason}")
            if inherited:
                serve_start_failure(listen["listen_sock"], reason)
            raise

        stop_signals: list[str] = []
        arrivals: Iterator[int] = count()

        def drain_once(signum: int, _frame: object) -> None:
            """The second SIGINT raises, so a wait on the main thread ends there. A signal may come inside
            the handler of the one before: next() is one step, a single call gets the 0."""
            name = signal.Signals(signum).name
            if name == "SIGINT" and name in stop_signals:
                raise KeyboardInterrupt
            stop_signals.append(name)
            if next(arrivals) == 0 and not ui.done.is_set():  # done: idle, its loop may be over
                ui.post(ui, Drain((source, census, ui.workers)))
            times = "again" if name == "SIGINT" else "twice"
            log.warning(f"{name}: stopping: the pages are closed, reads end, counts are stored. Ctrl+C {times} forces the exit")

        try:
            signal.signal(signal.SIGTERM, drain_once)
            signal.signal(signal.SIGINT, drain_once)
            while not ui.done.wait(1.0) and not stop_signals:
                pass
            if stop_signals:
                with shutdown_view.pending("drain", describe_busy_threads) as show_status:
                    while not ui.done.wait(shutdown_view.WAIT_TICK_S):
                        show_status()
        except KeyboardInterrupt:
            log.critical(f"forced exit, not waited for: {describe_busy_threads()}")
            os._exit(130)  # as a shell has it: 128 + SIGINT
    release_all_databases()
    log.info(f"stopped clean: {', '.join(stop_signals) or 'idle'}")


if __name__ == "__main__":
    main()
