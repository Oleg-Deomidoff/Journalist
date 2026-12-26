# SPDX-License-Identifier: AGPL-3.0-only
"""JournalSource and JournalCensus driven by their posts, on the host's journal."""

from __future__ import annotations

import os
import queue
import time
from dataclasses import replace

from gannet import ipc
from gannet.eqtp import EventQueueThread
from gannet.linux import mqueue
from gannet.thread import PollerShutdown
from gannet.vdom.server.scroll_ninja import Cancel, Cancelled, Close, Open, Progress, Tail, Window
from gannet.websocket.server import Flush, Flushed

import journalist.ram_index as ram_index
from journalist.census import JournalCensus, Subscribe, Counts, Unsubscribe
from journalist.ram_index import Budget, IndexState, RamIndex
from journalist.source import ALL_PRIORITIES, Entry, JournalSource, Query

_ALL = Query(priorities=ALL_PRIORITIES, this_boot=False, picks=frozenset(), excludes=frozenset(), filtered=False, since_us=0,
             until_us=0, greps=(), grep_regex=False)


class _Ninja:
    """The ScrollNinja's stand-in: what the source posts to it."""

    def __init__(self):
        self.got: queue.Queue = queue.Queue()

    def safe_send(self, src, event):
        self.got.put(event)

    def next_of(self, kind: type):
        while not isinstance(event := self.got.get(timeout=60), kind):
            pass
        return event


class _Receiver(EventQueueThread):
    def __init__(self, label: str):
        super().__init__(label)
        self.flushes: queue.Queue = queue.Queue()

    def state_generator(self):
        while True:
            _, event = yield "RECEIVING"
            if type(event) is PollerShutdown:
                return
            assert type(event) is Flushed, f"unaddressed {event!r}"
            self.flushes.put(event)


def _unlink(*labels: str) -> None:
    for label in labels:
        if os.path.exists("/dev/mqueue" + ipc.thread_queue(label)):
            mqueue.unlink_message_queue(ipc.thread_queue(label))


def _wait_state(index: RamIndex, *states: IndexState) -> None:
    deadline = time.monotonic() + 120
    while index.state not in states:
        assert time.monotonic() < deadline, f"index stayed {index.state}"
        time.sleep(0.02)


def test_the_source_thread_serves_a_view_from_open_to_close():
    with _Receiver("test-receiver") as receiver, JournalSource(label="test-source-thread") as source:
        ninja = _Ninja()
        source.post(ninja, Open(receiver))
        source.post(ninja, Tail(_ALL, 5))
        lines = ninja.next_of(Window).lines
        assert len(lines) == 5

        source.post(ninja, Tail(replace(_ALL, greps=("no line says this 7f3a9c",)), 5))
        ninja.next_of(Progress)
        source.post(ninja, Cancel())
        ninja.next_of(Cancelled)
        source.post(ninja, Tail(_ALL, 5))
        assert len(ninja.next_of(Window).lines) == 5

        source.post(ninja, Entry(lines[0].cursor, receiver))
        assert ninja.next_of(Entry).fields
        source.post(ninja, Tail(replace(_ALL, greps=("another 7f3a9c",)), 5))
        source.post(ninja, Close())
        source.post(ninja, Flush(receiver))
        receiver.flushes.get(timeout=60)
    _unlink("test-receiver", "test-source-thread")


def test_the_census_ram_index_goes_off_and_on_again(tmp_path, monkeypatch, channels_db):
    monkeypatch.setattr(ram_index, "RAM_CHOICE_PATH", tmp_path / "ram-search")
    index = RamIndex(Budget(2 << 20, "test"))
    with _Receiver("test-receiver") as receiver, JournalCensus(label="test-census-ram", index=index, channels_db=channels_db) as census:
        index.switch(False)  # while the first count fills it
        _wait_state(index, IndexState.OFF)
        index.switch(True)  # a Load of its own
        _wait_state(index, IndexState.WHOLE, IndexState.FULL)
        index.switch(False)  # while followed
        _wait_state(index, IndexState.OFF)
        index.switch(True)
        index.switch(False)  # while its own Load reads
        index.switch(True)
        _wait_state(index, IndexState.WHOLE, IndexState.FULL)

        ninja = _Ninja()
        census.post(ninja, Subscribe(receiver))
        while ninja.next_of(Counts).progress < 1.0:
            pass
        census.post(ninja, Unsubscribe())
        assert index.used > 0
    _unlink("test-receiver", "test-census-ram")
