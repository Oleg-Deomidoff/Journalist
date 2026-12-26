# SPDX-License-Identifier: AGPL-3.0-only
"""load.py — Load: the journal read file by file by worker threads, for the census's counts
(CountLoad) and the RAM index's chunks (IndexLoad).

FILES    *.journal and *.journal~ under JOURNAL_DIRS, newest first, each from its end back:
         the lines searched most come first, and a full budget keeps them.
WORKERS  GIL off (PYTHON_GIL=0): as many cores, each Reader on one thread. MIMALLOC_PURGE_DELAY=0
         gives pages back. Under the GIL, one.
PART     every PART_LINES lines and at a file's end. No unfinished file holds an unread line
         newer than its frontier.
"""

from __future__ import annotations

import glob
import logging
import os
import sys
import threading
from abc import ABC, abstractmethod
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, ClassVar, Iterator

from systemd import journal

from journalist.channel_lines import ChannelWalk, LineRuns, PartChannels, PartTally, Signals, read_line_number
from journalist.line_tally import ScopeTallies, subtract_counts
from journalist.ram_index import CHUNK_BYTES, Pending, RamIndex, return_freed_memory
from journalist.source import ONE_LINE, decode_field_value

log = logging.getLogger(__name__)

PART_LINES = 20_000
MAX_WORKERS = 4  # this host: 1 → 36 s and 71 MiB, 4 → 12 s and 76, 6 → 10 s and 105+
JOURNAL_DIRS = ("/run/log/journal", "/var/log/journal")


class NoJournalAccess(Exception):
    """No journal file can be read: permission."""


def list_journal_files() -> list[str]:
    return sorted(
        path
        for root in JOURNAL_DIRS
        for pattern in ("*.journal", "*.journal~")
        for path in glob.glob(f"{root}/*/{pattern}")
        if os.access(path, os.R_OK)
    )


def list_unreadable_dirs() -> list[str]:
    """The journal's directories, and the machines' in them, that give no line: refused themselves, or
    every journal file in them. A missing one is not here: journald keeps its files in one of the two."""
    unreadable = []
    dirs = list(JOURNAL_DIRS)
    for path in dirs:
        try:
            names = sorted(os.listdir(path))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except PermissionError:
            unreadable.append(path)
            continue

        if path in JOURNAL_DIRS:
            dirs.extend(f"{path}/{name}" for name in names)
            continue
        files = [f"{path}/{name}" for name in names if name.endswith((".journal", ".journal~"))]
        if files and not any(os.access(file, os.R_OK) for file in files):
            unreadable.append(path)
    return unreadable


def check_journal_access() -> None:
    """A journal with no file yet passes: there is nothing to read, and nothing refused."""
    unreadable = list_unreadable_dirs()
    if unreadable and not list_journal_files():
        raise NoJournalAccess(f"permission denied reading {', '.join(unreadable)}")


def count_workers() -> int:
    gil = getattr(sys, "_is_gil_enabled", lambda: True)()
    return 1 if gil else min(MAX_WORKERS, os.cpu_count() or 1)


class FieldTally:
    """Every journal field's name: how many lines carry it, and one value of it, as an example."""

    EXAMPLE_CHARS: ClassVar[int] = 80

    def __init__(self):
        self.lines: Counter = Counter()
        self.examples: dict[str, str] = {}

    def count_line(self, fields: dict) -> None:
        self.lines.update(fields.keys())
        if len(self.lines) > len(self.examples):  # a name not met before
            for name in fields.keys() - self.examples.keys():
                text = decode_field_value(fields[name])
                example = text[:self.EXAMPLE_CHARS].translate(ONE_LINE)
                self.examples[name] = example if example.isprintable() else f"(not printable, {len(text)} characters)"

    def add_tally(self, other: FieldTally) -> None:
        self.lines.update(other.lines)
        self.examples = other.examples | self.examples

    def subtract_tally(self, other: FieldTally) -> None:
        subtract_counts(self.lines, other.lines)
        self.examples = {name: self.examples[name] for name in self.lines}


@dataclass(frozen=True)
class FileKey:
    """Which journal file: its first line's sequence and number. A rotation's rename keeps it."""
    sequence: str
    line_first: int


@dataclass(frozen=True)
class JournalFile:
    path: str
    key: FileKey
    line_last: int

    @property
    def is_closed(self) -> bool:
        """Rotated: journald writes no more into it."""
        return "@" in os.path.basename(self.path) or self.path.endswith("~")


@dataclass(frozen=True)
class FileCount:
    """A file's lines after number counted_to, up to line_last: as they are stored."""
    key: FileKey
    counted_to: int
    line_last: int
    scopes: ScopeTallies
    names: FieldTally
    signals: dict[int, Signals] = field(default_factory=dict)  # by channel


@dataclass(frozen=True)
class GoneFiles:
    """Files journald dropped: each with its newest line counted, and their counts together."""
    files: tuple[tuple[FileKey, int], ...]
    scopes: ScopeTallies
    names: FieldTally


@dataclass(frozen=True)
class Part:
    """A worker's counts since its last Part, and how far back it has read the file."""
    path: str
    frontier_us: int
    done: bool
    lines: int
    names: FieldTally = field(default_factory=FieldTally)
    channels: dict[int, PartTally] = field(default_factory=dict)  # empty: an IndexLoad's, or a file that did not open
    scopes: ScopeTallies = field(default_factory=ScopeTallies)  # likewise
    key: FileKey | None = None  # None: likewise
    counted_to: int = 0  # the number the count goes on from; 0: the whole file
    line_last: int = 0  # the newest line counted; 0: none after counted_to


def read_file_ids() -> set[tuple[int, int]]:
    """Every journal file as (device, inode): a rotation renames a file, it keeps its id."""
    ids = set()
    for path in list_journal_files():
        try:
            stat = os.stat(path)
        except FileNotFoundError:
            continue  # journald dropped it since the listing
        ids.add((stat.st_dev, stat.st_ino))
    return ids


def read_journal_files() -> list[JournalFile]:
    """Those with a line. One that does not open, or was dropped since the listing, is not here."""
    files = []
    for path in list_journal_files():
        try:
            reader = journal.Reader(files=[path])
        except OSError as exc:
            log.warning(f"{path}: {exc}")
            continue
        try:
            reader.seek_head()
            if reader._next():
                key = FileKey(*read_line_number(reader._get_cursor()))
                reader.seek_tail()
                reader._previous()
                files.append(JournalFile(path, key, read_line_number(reader._get_cursor())[1]))
        finally:
            reader.close()
    return files


def read_last_time(path: str) -> int:
    """The file's newest line, µs; 0 when it cannot be read."""
    try:
        reader = journal.Reader(files=[path])
    except OSError:
        return 0
    try:
        reader.seek_tail()
        return reader._get_realtime() if reader._previous() else 0
    finally:
        reader.close()


class Load(ABC):
    """Worker threads over the files, posting Parts."""

    def __init__(self, files: dict[str, int], start_us: int, post: Callable[[Part], None]):
        self.start_us: int = start_us  # a newer line is the census follower's
        self.post: Callable[[Part], None] = post
        self._queue: list[str] = sorted(files, key=files.get, reverse=True)  # newest file first
        self._lock: threading.Lock = threading.Lock()
        self._stopping: bool = False
        self._threads: list[threading.Thread] = [
            threading.Thread(target=self.read_queued_files, name=f"journal-load-{i}", daemon=True)
            for i in range(min(count_workers(), max(1, len(self._queue))))
        ]

    def start(self) -> Load:
        for thread in self._threads:
            thread.start()
        return self

    def join(self) -> None:
        """Every file read."""
        for thread in self._threads:
            thread.join()

    def stop(self) -> None:
        """Once or again; each worker ends at its next Part. A Load never started has nothing
        to join."""
        self._stopping = True
        for thread in self._threads:
            if thread.ident is not None:
                thread.join()

    def pop_next_path(self) -> str:
        """"" once the queue is empty or the Load stops."""
        with self._lock:
            return self._queue.pop(0) if self._queue and not self._stopping else ""

    def read_queued_files(self) -> None:
        os.nice(10)  # this thread alone: on a slow machine the pages' threads run first
        while path := self.pop_next_path():
            try:
                reader = journal.Reader(files=[path])
            except OSError as exc:
                log.warning(f"{path}: {exc}")
                self.post(Part(path, 0, True, 0))
                continue
            try:
                self.read_file(reader, path)
            finally:
                reader.close()

    @abstractmethod
    def read_file(self, reader: journal.Reader, path: str) -> None:
        """From its end back: a Part every PART_LINES lines, and one that is done."""

    @staticmethod
    def step_file_back(reader: journal.Reader, path: str) -> bool:
        """A file corrupted partway (EBADMSG) ends there, as a plain Reader's walk does."""
        try:
            return reader._previous()
        except OSError as exc:
            log.warning(f"{path}: {exc}, read up to here")
            return False


class CountLoad(Load):
    """The census's counts and the channels' lines: of each file the lines after the one its saved
    count goes to."""

    def __init__(self, files: dict[str, int], start_us: int, post: Callable[[Part], None], walk: ChannelWalk,
                 counted_to: dict[FileKey, int]):
        super().__init__(files, start_us, post)
        self.walk: ChannelWalk = walk
        self.counted_to: dict[FileKey, int] = counted_to  # a file not in it is read whole

    def read_file(self, reader: journal.Reader, path: str) -> None:
        """The follower's lines are the file's newest ones: only those before the first line
        counted are left to it, whatever time a later one gives."""
        reader.seek_head()
        if not reader._next():
            self.post(Part(path, 0, True, 0))
            return

        key = FileKey(*read_line_number(reader._get_cursor()))
        counted_to = self.counted_to.get(key, 0)
        follower_from = self.walk.last_numbers.get(key.sequence)
        names, channels = FieldTally(), PartChannels(self.walk)
        frontier, lines, line_last = self.start_us, 0, 0
        reader.seek_tail()
        while self.step_file_back(reader, path):
            sequence, number = read_line_number(reader._get_cursor())
            if number <= counted_to:
                break
            us = reader._get_realtime()
            if not line_last:
                if us > self.start_us or (follower_from is not None and number > follower_from):
                    continue
                line_last = number

            fields = reader._get_all()
            names.count_line(fields)
            channels.count_line(sequence, number, us, fields)
            frontier = min(frontier, us)
            lines += 1
            if lines % PART_LINES == 0:
                tallies = channels.compose_tallies()
                self.post(Part(path, frontier, False, PART_LINES, names, tallies, channels.scopes, key, counted_to, line_last))
                names, channels = FieldTally(), PartChannels(self.walk)
                if self._stopping:
                    return

        tallies = channels.compose_tallies()
        self.post(Part(path, 0, True, lines % PART_LINES, names, tallies, channels.scopes, key, counted_to, line_last))


class IndexLoad(Load):
    """The RAM index's chunks."""

    def __init__(self, files: dict[str, int], start_us: int, post: Callable[[Part], None], index: RamIndex):
        super().__init__(files, start_us, post)
        self.index: RamIndex = index

    def read_file(self, reader: journal.Reader, path: str) -> None:
        pending, frontier, lines = Pending(), self.start_us, 0
        reader.seek_tail()
        while self.step_file_back(reader, path):
            us = reader._get_realtime()
            if us > self.start_us:
                continue
            try:
                text = reader._get("MESSAGE")
            except KeyError:
                text = b""
            pending.add_line(text, us)
            if pending.size >= CHUNK_BYTES:
                self.seal_into_index(pending)

            frontier = min(frontier, us)
            lines += 1
            if lines % PART_LINES == 0:
                self.post(Part(path, frontier, False, PART_LINES))
                if self._stopping:
                    return

        if pending.times:
            self.seal_into_index(pending)
        self.post(Part(path, 0, True, lines % PART_LINES))

    def seal_into_index(self, pending: Pending) -> None:
        self.index.add_chunk(pending.seal())  # past the budget the index evicts its oldest
        return_freed_memory()


def read_line_runs(path: str, key: FileKey, line_last: int, runs: LineRuns) -> Iterator[None]:
    """The file's lines that lie between another one's first and last into runs; a pause every
    few thousand lines."""
    try:
        reader = journal.Reader(files=[path])
    except FileNotFoundError:
        return  # journald dropped it since the listing: its lines are gone too
    try:
        reader.seek_tail()
        read = 0
        while Load.step_file_back(reader, path):
            sequence, number = read_line_number(reader._get_cursor())
            if sequence != key.sequence or number < key.line_first:
                return
            if number <= line_last:
                runs.add_line(sequence, number)
            read += 1
            if read % 5_000 == 0:
                yield
    finally:
        reader.close()
