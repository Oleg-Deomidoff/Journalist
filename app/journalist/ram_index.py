# SPDX-License-Identifier: AGPL-3.0-only
"""ram_index.py — RamIndex: the journal's messages held in RAM, so a search lands on its lines
without reading every entry in between.

ARENA   chunks of about CHUNK_BYTES: messages joined by "\\n", their lengths and time steps,
        each zstd-compressed (logs repeat, 15-30x). A search decompresses a chunk and runs
        its own regex on the str: case and \\w mean for Cyrillic what they do on the line.
LITERAL an ASCII term, no regex: bytes.find in the lowered bytes, no decode, no regex; the
        lines' starts and times unpacked only on a hit. re.I folds four non-ASCII letters onto
        ASCII (ASCII_FOLDS): a chunk holding one, noted at its seal, is searched as str.
BUILD   the census's workers seal each file's chunks, newest file first; appended lines go
        through Fill. Switched on later, a Load for the index alone.
COVER   (lo_us, hi_us), both open: lines inside are indexed; the read jumps only inside.
HINTS   one RamSearch per pattern, shared by its readers; SEARCH_THREADS (GIL off), newest
        first. A superset: the read tests every line it lands on.
SWITCH  off empties it and gives the memory back; the choice is stored (RAM_CHOICE_PATH).
BUDGET  compressed bytes; past it the chunk with the oldest newest-line goes. plan_budget:
        off, MiB, or auto — off under MIN_RAM, else min(MAX_AUTO, all/64, available/16).
ORDER   a line whose time steps back across a jump (a clock set back) can be passed over.
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
import sys
import threading
import time
from array import array
from bisect import bisect_left, bisect_right
from concurrent.futures import Future, ThreadPoolExecutor, wait
from compression import zstd
from itertools import accumulate
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from functools import partial
from pathlib import Path
from typing import Callable, Generator
from zoneinfo import ZoneInfo

from gannet.eqtp import EventQueueThread

log = logging.getLogger(__name__)

CHUNK_BYTES = 1 << 20
TAIL_SEAL_BYTES = 256 << 10  # appended lines seal into a chunk at this size,
TAIL_SEAL_S = 5.0
ZSTD_LEVEL = 3
MIN_RAM = 1 << 30
MAX_AUTO = 256 << 20
MIN_BUDGET = 8 << 20
SEARCH_THREADS = 4
# İ ı ſ K in UTF-8: the non-ASCII letters re.IGNORECASE matches to a-z
ASCII_FOLDS = (
    "\u0130".encode(),
    "\u0131".encode(),
    "\u017f".encode(),
    "\u212a".encode(),
)
SETTING_ENV = "JOURNALIST_RAM_SEARCH"
RAM_CHOICE_PATH = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "journalist" / "ram-search"


class IndexState(Enum):
    OFF = "off"
    BUILDING = "building"
    WHOLE = "whole"
    FULL = "full"


def read_ram_choice() -> bool:
    """The bar's last choice; on when it was never made."""
    try:
        return RAM_CHOICE_PATH.read_text().strip() != "off"
    except OSError:
        return True


def store_ram_choice(on: bool) -> None:
    RAM_CHOICE_PATH.parent.mkdir(parents=True, exist_ok=True)
    RAM_CHOICE_PATH.write_text("on\n" if on else "off\n")


def format_mib(n: int) -> str:
    return f"{n / (1 << 20):.0f} MiB"


def format_gib(n: int) -> str:
    return f"{n / (1 << 30):.1f} GiB"


@dataclass(frozen=True)
class Budget:
    bytes: int  # 0: RAM search off
    why: str  # how it came to be, for the page


def read_meminfo(path: str = "/proc/meminfo") -> dict[str, int]:
    """Bytes by field."""
    fields = {}
    for line in Path(path).read_text().splitlines():
        name, _, rest = line.partition(":")
        value = rest.split()
        if value and value[0].isdigit():
            fields[name] = int(value[0]) * (1024 if value[1:] == ["kB"] else 1)
    return fields


def read_cgroup_max() -> int | None:
    """This process's cgroup v2 memory.max; None when unlimited or not found."""
    try:
        rel = next(
            line[3:]
            for line in Path("/proc/self/cgroup").read_text().splitlines()
            if line.startswith("0::")
        )
        raw = Path(f"/sys/fs/cgroup{rel}/memory.max").read_text().strip()
    except (OSError, StopIteration):
        return None
    return None if raw == "max" else int(raw)


def plan_budget(setting: str, meminfo: dict[str, int], cgroup_max: int | None) -> Budget:
    """setting: auto, off, or MiB (JOURNALIST_RAM_SEARCH, --ram-search). ValueError for anything else."""
    setting = setting.strip().lower()
    if setting in ("off", "0"):
        return Budget(0, f"off in the settings ({SETTING_ENV}=off)")
    if setting != "auto":
        if not setting.isdigit():
            raise ValueError(f"{SETTING_ENV}: auto, off or a size in MiB, not {setting!r}")
        return Budget(int(setting) << 20, f"{setting} MiB, set ({SETTING_ENV})")
    total = meminfo["MemTotal"] if cgroup_max is None else min(meminfo["MemTotal"], cgroup_max)
    if total < MIN_RAM:
        return Budget(0, f"off: {format_gib(total)} of RAM in all, under {format_gib(MIN_RAM)} — too little to spare")
    size = min(MAX_AUTO, total // 64, meminfo.get("MemAvailable", total) // 16)
    if size < MIN_BUDGET:
        return Budget(0, f"off: {format_gib(meminfo.get('MemAvailable', 0))} of RAM free")
    return Budget(size, f"auto: of {format_gib(total)} RAM, 1/64 up to {format_mib(MAX_AUTO)}, compressed")


class Chunk:
    """Compressed: the messages' UTF-8 joined by "\\n", their lengths (array 'I'), their µs
    as steps (array 'q'); lo, hi the earliest and latest time."""

    __slots__ = (
        "data",
        "lengths",
        "steps",
        "lines",
        "lo",
        "hi",
        "raw",
        "nbytes",
        "folds",
    )

    def __init__(self, data: bytes | bytearray, starts: array, times: array):
        ends = starts[1:].tolist() + [len(data)]
        lengths = array("I", (
            end - start
            for start, end in zip(starts, ends)
        ))
        steps = array("q", [times[0]]) + array("q", (
            later - earlier
            for earlier, later in zip(times, times[1:])
        ))

        self.data: bytes = zstd.compress(data, level=ZSTD_LEVEL)
        self.lengths: bytes = zstd.compress(lengths.tobytes(), level=ZSTD_LEVEL)
        self.steps: bytes = zstd.compress(steps.tobytes(), level=ZSTD_LEVEL)
        self.lines: int = len(times)
        self.raw: int = len(data)
        self.folds: bool = any(fold in data for fold in ASCII_FOLDS)
        self.lo: int = min(times)
        self.hi: int = max(times)
        self.nbytes: int = sum(
            sys.getsizeof(buffer)
            for buffer in (self.data, self.lengths, self.steps)
        ) + 64

    def unpack(self) -> tuple[bytes, array, array]:
        """The messages, each one's start byte, its µs."""
        starts, times = self.unpack_lines()
        return zstd.decompress(self.data), starts, times

    def unpack_lines(self) -> tuple[array, array]:
        """Each message's start byte, its µs."""
        lengths, steps = array("I"), array("q")
        lengths.frombytes(zstd.decompress(self.lengths))
        steps.frombytes(zstd.decompress(self.steps))
        return array("I", accumulate(lengths, initial=0))[:-1], array("q", accumulate(steps))

    @staticmethod
    def decode_messages(data: bytes, starts: array) -> tuple[str, array]:
        """Decoded, with each message's start in characters: the bytes' own starts when all
        is ASCII, else counted message by message."""
        text = data.decode("utf-8", "replace")
        if len(text) == len(data):
            return text, starts
        chars, at = array("I"), 0
        ends = starts[1:].tolist() + [len(data)]
        for begin, end in zip(starts, ends):
            chars.append(at)
            at += len(data[begin:end].decode("utf-8", "replace"))
        return text, chars

    def find_candidate_times(self, pattern: re.Pattern) -> array:
        data, starts, times = self.unpack()
        text, chars = self.decode_messages(data, starts)
        return collect_match_times(pattern, text, chars, times)

    def find_literal_times(self, term: bytes, pattern: re.Pattern) -> array:
        """term: pattern's text, ASCII, lowered."""
        if self.folds:
            return self.find_candidate_times(pattern)

        lowered = zstd.decompress(self.data).lower()
        times_hit = array("q")
        pos = lowered.find(term)
        if pos < 0:
            return times_hit

        starts, times = self.unpack_lines()
        last = len(starts) - 1
        while pos >= 0:
            k = bisect_right(starts, pos) - 1
            times_hit.append(times[k])
            if k == last:
                break
            pos = lowered.find(term, starts[k + 1])
        return array("q", sorted(times_hit))


def collect_match_times(pattern: re.Pattern, messages: str | bytes, starts: array, times: array) -> array:
    """The times of the lines the pattern matches, ascending; starts in messages' own units.
    The search goes on from the next line's start: a match that ran on past its line hides
    nothing after it."""
    times_hit = array("q")
    pos, last = 0, len(starts) - 1
    while (m := pattern.search(messages, pos)) is not None:
        k = bisect_right(starts, m.start()) - 1
        times_hit.append(times[k])
        if k == last:
            break
        pos = starts[k + 1]
    return array("q", sorted(times_hit))


class Pending:
    """Lines not sealed yet, in one bytearray."""

    def __init__(self):
        self.buf: bytearray = bytearray()
        self.starts: array = array("I")
        self.times: array = array("q")
        self.since: float = 0.0  # monotonic time of the first line

    @property
    def size(self) -> int:
        return len(self.buf)

    def add_line(self, message: bytes, us: int) -> None:
        if not self.times:
            self.since = time.monotonic()
        self.starts.append(len(self.buf))
        self.buf += message
        self.buf += b"\n"
        self.times.append(us)

    def seal(self) -> Chunk:
        chunk = Chunk(self.buf, self.starts, self.times)  # compressed from the buffer itself: no copy
        self.__init__()  # empty again
        return chunk


class RamIndex:
    """Shared: the census's workers add chunks, reads search them, the bar switches it."""

    def __init__(self, budget: Budget, enabled: bool = True):
        self.budget: Budget = budget
        self.enabled: bool = enabled  # the bar's switch
        self.owner: EventQueueThread | None = None  # the census thread, which fills it
        self.state: IndexState = IndexState.BUILDING if self.on else IndexState.OFF
        self.head_us: int = 0  # the journal's first line
        self.start_us: int = 0  # where the walk back began
        # APPROVED by the owner: the chunks (the census adds them) and the searches (readers on
        # the source's thread and the page server's workers open and close them) are shared
        self._lock: threading.Lock = threading.Lock()
        self._chunks: dict[int, Chunk] = {}
        self._order: tuple[tuple[int, Chunk], ...] = ()  # by lo
        self._ids: int = 0
        self.used: int = 0
        self.read_us: int | None = None  # the census's floor: every line newer is read; None: not yet
        self.evicted_us: int = 0  # the newest line of a chunk the budget evicted
        self.hi_us: int = 0
        self.searches: dict[tuple[str, int], RamSearch] = {}  # by its MULTILINE pattern and flags
        gil = getattr(sys, "_is_gil_enabled", lambda: True)()
        self._pool: ThreadPoolExecutor | None = None if gil else ThreadPoolExecutor(SEARCH_THREADS, thread_name_prefix="ram-search")

    @property
    def on(self) -> bool:
        return self.budget.bytes > 0 and self.enabled

    def switch(self, on: bool) -> None:
        """From the bar, any thread: stored, then the census thread builds or empties it."""
        self.enabled = on
        store_ram_choice(on)
        if self.owner is not None:
            self.owner.post(self.owner, SetRam(on))

    def clear(self) -> None:
        with self._lock:
            for search in self.searches.values():
                for i in self._chunks:
                    search.drop_chunk(i)
            self._chunks.clear()
            self._order = ()
            self.used = self.hi_us = self.evicted_us = 0
            self.read_us = None
        self.state = IndexState.BUILDING if self.on else IndexState.OFF

    def measure_progress(self) -> float:
        """0..1 of the journal's time span indexed, while building; 1 otherwise."""
        lo, hi = self.read_covered_span()
        if self.state is IndexState.BUILDING and hi and self.start_us > self.head_us:
            return min(max((self.start_us - lo) / (self.start_us - self.head_us), 0.0), 1.0)
        waiting = self.state is IndexState.BUILDING or (self.on and self.state is IndexState.OFF)
        return 0.0 if waiting else 1.0

    def count_totals(self) -> tuple[int, int]:
        """The lines indexed and their messages' size before compression."""
        with self._lock:
            chunks = list(self._chunks.values())
        lines = sum(
            chunk.lines
            for chunk in chunks
        )
        raw = sum(
            chunk.raw
            for chunk in chunks
        )
        return lines, raw

    def add_chunk(self, chunk: Chunk) -> None:
        """Past the budget the chunk whose newest line is oldest goes, this one too when it is:
        whatever the order the workers seal in, the newest lines stay."""
        with self._lock:
            self._chunks[self._ids] = chunk
            self._ids += 1
            self.used += chunk.nbytes
            while self.used > self.budget.bytes and len(self._chunks) > 1:
                oldest = min(self._chunks, key=lambda i: self._chunks[i].hi)
                evicted = self._chunks.pop(oldest)
                for search in self.searches.values():
                    search.drop_chunk(oldest)
                self.used -= evicted.nbytes
                self.evicted_us = max(self.evicted_us, evicted.hi)
                self.state = IndexState.FULL
            self._order = tuple(sorted(self._chunks.items(), key=lambda item: item[1].lo))
            self.hi_us = max(
                indexed.hi
                for indexed in self._chunks.values()
            )

    def set_read_floor(self, read_us: int) -> None:
        """The census's frontier: every line newer than it is read; 0 once all are."""
        with self._lock:
            self.read_us = read_us

    def read_covered_span(self) -> tuple[int, int]:
        """Open bounds: read and not evicted."""
        with self._lock:
            if self.read_us is None or not self.hi_us:
                return 0, 0
            return max(self.read_us, self.evicted_us), self.hi_us

    def open_search(self, pattern: re.Pattern) -> RamSearch:
        """The pattern's live search, made by its first reader: every chunk indexed is submitted,
        newest first. Its reader count is one more."""
        hint = re.compile(pattern.pattern, pattern.flags | re.MULTILINE)
        with self._lock:
            search = self.searches.get((hint.pattern, hint.flags))
            if search is None:
                search = self.searches[hint.pattern, hint.flags] = RamSearch(hint, self._pool)
                for i, chunk in reversed(self._order):
                    search.submit_chunk(i, chunk)
            search.readers += 1
        return search

    def close_search(self, search: RamSearch) -> None:
        """One reader less; the last one's close drops the search and cancels its chunks not begun."""
        with self._lock:
            search.readers -= 1
            assert search.readers >= 0, f"{search}: closed more often than opened"
            if not search.readers:
                del self.searches[search.hint.pattern, search.hint.flags]
                search.cancel_chunks()

    def collect_chunk_hits(self, search: RamSearch, i: int, chunk: Chunk) -> Generator[None, None, array]:
        """The chunk's hint times: submitted now when no read needed it before, then awaited a
        pause at a time; under the GIL searched here."""
        with self._lock:
            hits = search.submit_chunk(i, chunk)
        if isinstance(hits, Future):
            while not hits.done():
                wait([hits], timeout=0.02)
                yield
            return hits.result()
        if hits is None:
            hits = search.find_chunk_times(chunk)
            with self._lock:
                search.hits[i] = hits
            yield
        return hits

    def find_next_candidate(self, search: RamSearch, us: int) -> Generator[None, None, int | None]:
        """The earliest candidate time at or after us; a pause after each chunk searched."""
        best = None
        for i, chunk in self._order:
            if chunk.hi < us or (best is not None and chunk.lo > best):
                continue
            times = yield from self.collect_chunk_hits(search, i, chunk)
            k = bisect_left(times, us)
            if k < len(times) and (best is None or times[k] < best):
                best = times[k]
        return best

    def find_previous_candidate(self, search: RamSearch, us: int) -> Generator[None, None, int | None]:
        """The latest candidate time at or before us; a pause after each chunk searched."""
        best = None
        for i, chunk in reversed(self._order):
            if chunk.lo > us or (best is not None and chunk.hi < best):
                continue
            times = yield from self.collect_chunk_hits(search, i, chunk)
            k = bisect_right(times, us)
            if k and (best is None or times[k - 1] > best):
                best = times[k - 1]
        return best


class RamSearch:
    """Shared chunk hits, changed under the index's lock."""

    def __init__(self, hint: re.Pattern, pool: ThreadPoolExecutor | None):
        """A term that is re.escape of its own text, ASCII: searched as lowered bytes."""
        self.hint: re.Pattern = hint
        self.pool: ThreadPoolExecutor | None = pool
        term = re.sub(r"\\(.)", r"\1", hint.pattern, flags=re.DOTALL)
        self.find_chunk_times: Callable[[Chunk], array] = (
            partial(Chunk.find_literal_times, term=term.encode().lower(), pattern=hint)
            if term.isascii() and re.escape(term) == hint.pattern
            else partial(Chunk.find_candidate_times, pattern=hint)
        )
        self.hits: dict[int, array | Future] = {}  # a chunk's candidate times, a Future while searched
        self.readers: int = 0

    def __repr__(self) -> str:
        return f"<RamSearch {self.hint.pattern!r} readers={self.readers}>"

    def submit_chunk(self, i: int, chunk: Chunk) -> array | Future | None:
        """Hits, submitted when new; None under the GIL."""
        if i not in self.hits and self.pool is not None:
            self.hits[i] = self.pool.submit(self.find_chunk_times, chunk)
        return self.hits.get(i)

    def drop_chunk(self, i: int) -> None:
        """An evicted chunk's hits: its search cancelled when not begun."""
        hits = self.hits.pop(i, None)
        if isinstance(hits, Future):
            hits.cancel()

    def cancel_chunks(self) -> None:
        for hits in self.hits.values():
            if isinstance(hits, Future):
                hits.cancel()


class SearchView:
    """A reader's terms: nearest candidate of any."""

    def __init__(self, index: RamIndex, patterns: tuple[re.Pattern, ...]):
        self.index: RamIndex = index
        self.searches: tuple[RamSearch, ...] = tuple(
            index.open_search(pattern)
            for pattern in patterns
        )

    def find_next_candidate(self, us: int) -> Generator[None, None, int | None]:
        nearest = []
        for search in self.searches:
            nearest.append((yield from self.index.find_next_candidate(search, us)))
        return min(
            (t for t in nearest if t is not None),
            default=None
        )

    def find_previous_candidate(self, us: int) -> Generator[None, None, int | None]:
        nearest = []
        for search in self.searches:
            nearest.append((yield from self.index.find_previous_candidate(search, us)))
        return max(
            (t for t in nearest if t is not None),
            default=None
        )

    def close(self) -> None:
        for search in self.searches:
            self.index.close_search(search)


def compose_switch_label(index: RamIndex | None, zone: str) -> tuple[str, str]:
    """The search bar's RAM switch: its title with the RAM it uses; how a search runs, and what a click does."""
    detail = describe_search_mode(index, zone)[1]
    if index is None or not index.budget.bytes:
        return "RAM off", detail
    if not index.enabled:
        return "RAM off", f"{detail} Click to hold the journal in up to {format_mib(index.budget.bytes)}."
    return f"RAM on {format_mib(index.used)}", f"{detail} Click to turn it off and free it."


def describe_search_mode(index: RamIndex | None, zone: str) -> tuple[str, str]:
    """(label, detail) of how a search runs, for the search field and the selection's
    button: RAM and what it covers, or a scan of every line and why."""
    if index is None or not index.on:
        if index is None:
            why = "off"
        else:
            why = "off, from the bar" if index.budget.bytes else index.budget.why
        return "scan", f"Scan search: every line is read. RAM search {why}."

    lo, hi = index.read_covered_span()
    used, budget = format_mib(index.used), format_mib(index.budget.bytes)
    if not hi:
        return "RAM …", f"RAM search: starting, {budget} for it ({index.budget.why}); till then every line is read."

    first = datetime.fromtimestamp(max(lo, index.head_us) / 1e6, ZoneInfo(zone))
    since = first.strftime("%b %-d %H:%M")
    covers = {
        IndexState.BUILDING: f"lines since {since}, reading further back",
        IndexState.FULL: f"lines since {since}, the budget full; older lines are read one by one",
        IndexState.WHOLE: "the whole journal",
    }[index.state]
    mark = "…" if index.state is IndexState.BUILDING else ""
    return f"RAM {used}{mark}", f"RAM search: {used} of {budget} holds {covers}. Budget {index.budget.why}."


def read_message(fields: dict) -> bytes:
    return fields.get("MESSAGE") or b""


class Fill:
    """A RamIndex filling: worker chunks and appended lines."""

    def __init__(self, index: RamIndex, head_us: int, start_us: int):
        self.index: RamIndex = index
        index.clear()
        index.head_us, index.start_us = head_us, start_us
        self.newer: Pending = Pending()
        self.started: float = time.monotonic()

    def finish_filling(self) -> None:
        """Every file read: the whole journal indexed, or as much as the budget took."""
        if self.index.state is IndexState.BUILDING:
            self.index.state = IndexState.WHOLE
            self.index.set_read_floor(0)
        return_freed_memory()

        lines, raw = self.index.count_totals()
        took = time.monotonic() - self.started
        log.info(f"RAM search {self.index.state.value}: {lines:,} lines, {format_mib(raw)} of messages held in "
                 f"{format_mib(self.index.used)} ({raw / max(self.index.used, 1):.0f}x), in {took:.1f} s "
                 f"({lines / max(took, 1e-6):,.0f} lines/s)")

    def add_appended_line(self, text: bytes, us: int) -> None:
        self.newer.add_line(text, us)

    def seal_due_lines(self) -> None:
        """After a batch appended: sealed once big or old enough; till then the read scans it."""
        if self.newer.times and (self.newer.size >= TAIL_SEAL_BYTES or time.monotonic() - self.newer.since >= TAIL_SEAL_S):
            self.index.add_chunk(self.newer.seal())


@dataclass(frozen=True)
class SetRam:
    """The bar's switch, to the census thread."""
    on: bool


def return_freed_memory() -> None:
    """Freed memory back to the system: glibc keeps freed heap otherwise — building, each
    chunk's buffer and the compressor's scratch, ~75 MB for this host's journal."""
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass
