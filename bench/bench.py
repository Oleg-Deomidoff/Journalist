#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""bench.py — Journalist measured on the local journal, as a browser uses it.

RUNS     a fresh journal.py of its own (its own --app-name: the running journalist is left
         alone), over a WebSocket like the page: <hello>, the list's viewport, <search>.
TIMES    the server's own log gives what happens inside it (journal.py's milestones: the
         counts, the RAM index, each search's window); the client gives what a viewer waits for.
COMPARE  the same searches with RAM search off (every line read, as journalctl --grep does), and
         journalctl --grep itself for the same newest lines.
OUTPUT   Markdown tables on stdout; --json FILE for the numbers.

    make bench            # or: .venv/bin/python3 bench/bench.py --terms error segfault ...
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import wsproto
import wsproto.events as wse
from wsproto import ConnectionType

APP = Path(__file__).resolve().parent.parent / "app"
# as journalist.service runs it: free-threaded, the GIL off, mimalloc purging at once
PYTHON = Path(os.environ["GANNET_DIR"]) / ".venv-t/bin/python3"  # GANNET_DIR: make.env, exported by make bench
SERVICE_ENV = {"PYTHON_GIL": "0", "MIMALLOC_PURGE_DELAY": "0"}
TERMS = ("error", "out of memory", "segfault", "USB disconnect", "zq-nothing-xyz")
ROWS = 40  # the viewport a 900 px page reports
_STAMP = re.compile(r"^(\d\d):(\d\d):(\d\d)\.(\d{3}) ")


class Server:
    """journal.py on a port, its log kept with each line's arrival time."""

    def __init__(self, port: int, ram: str):
        self.port = port
        self.lines: list[tuple[float, str]] = []
        self.launched = time.monotonic()
        self.proc = subprocess.Popen(
            [str(PYTHON), "journal.py", "--port", str(port), "--label", f"bench{port}",
             "--app-name", f"bench{port}", "--ram-search", ram],
            cwd=APP, env={**os.environ, **SERVICE_ENV}, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.proc.stderr:
            self.lines.append((time.monotonic(), line.rstrip("\n")))

    def wait_line(self, pattern: str, after: float = 0.0, timeout: float = 60) -> tuple[float, str]:
        """The first log line past `after` matching pattern: (its arrival, its text)."""
        found = re.compile(pattern)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for at, line in list(self.lines):
                if at >= after and found.search(line):
                    return at, line
            time.sleep(0.01)
        raise TimeoutError(f"no log line /{pattern}/ in {timeout} s")

    def listening(self) -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                time.sleep(0.01)
        raise TimeoutError("journal.py did not listen")

    def rss_mib(self) -> tuple[float, float]:
        """(its own memory, the journal files mapped): RssAnon, RssFile — the second is page
        cache libsystemd maps, shared with every other reader and given back under pressure."""
        status = dict(line.split(":", 1) for line in Path(f"/proc/{self.proc.pid}/status").read_text().splitlines())
        return tuple(int(status[k].split()[0]) / 1024 for k in ("RssAnon", "RssFile"))

    def stop(self) -> None:
        self.proc.terminate()
        self.proc.wait(timeout=30)


class Page:
    """One browser page: a WebSocket session, its frames read on a thread."""

    def __init__(self, port: int, query: dict[str, str] | None = None):
        self.started = time.monotonic()
        self.sock = socket.create_connection(("127.0.0.1", port))
        self.ws = wsproto.WSConnection(ConnectionType.CLIENT)
        target = "/" + ("?" + urlencode(query) if query else "")
        self.sock.sendall(self.ws.send(wse.Request(host="localhost", target=target)))
        self.frames: list[tuple[float, str]] = []
        self.ninja = self.journalist = None
        self._lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()

    def _send(self, text: str) -> None:
        with self._lock:
            self.sock.sendall(self.ws.send(wse.TextMessage(data=text)))

    def _read(self) -> None:
        buf = ""
        while data := self._recv():
            self.ws.receive_data(data)
            for ev in self.ws.events():
                if isinstance(ev, wse.AcceptConnection):
                    self._send('<hello width="1600" height="900" tz="UTC"/>')
                elif isinstance(ev, wse.TextMessage):
                    buf += ev.data
                    if not ev.message_finished:
                        continue
                    if self.ninja is None and (m := re.search(r'<ScrollNinja id="([^"]+)"', buf)):
                        self.journalist = re.search(r'<Journalist id="([^"]+)"', buf).group(1)
                        self.ninja = m.group(1)
                        self._send(f"{self.ninja}\tviewport\t{ROWS}")
                    self.frames.append((time.monotonic(), buf))
                    buf = ""

    def _recv(self) -> bytes:
        try:
            return self.sock.recv(1 << 20)
        except OSError:
            return b""  # closed by close()

    def first_rows(self, after: float = 0.0, timeout: float = 60) -> float:
        """When the first frame with lines arrived past `after`."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for at, frame in list(self.frames):
                if at >= after and "<row " in frame:
                    return at
            time.sleep(0.002)
        raise TimeoutError("no lines")

    def search(self, text: str) -> float:
        sent = time.monotonic()
        attr = text.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
        self._send(f'<search text="{attr}" literal="1">#{self.journalist}</search>')
        return sent

    def close(self) -> None:
        self.sock.close()


def _ms(s: float) -> str:
    return f"{s * 1000:,.0f} ms" if s < 10 else f"{s:,.1f} s"


def _search_line(line: str) -> dict:
    m = re.search(r"\((RAM, ([\d,]+) jumps|scan)\): (\d+) lines in ([\d,]+) ms, ([\d,]+) read", line)
    return {"how": "RAM" if m.group(2) else "scan", "jumps": int((m.group(2) or "0").replace(",", "")),
            "lines": int(m.group(3)), "server_ms": int(m.group(4).replace(",", "")),
            "read": int(m.group(5).replace(",", ""))}


def searches(server: Server, terms: tuple[str, ...]) -> list[dict]:
    page = Page(server.port, {"boot": "all"})
    page.first_rows()
    results = []
    for term in terms:
        sent = page.search(term)
        at, line = server.wait_line(rf"search {re.escape(repr((term,)))} ", after=sent)
        result = {"term": term, **_search_line(line), "until_log_s": at - sent}
        try:
            result["client_s"] = page.first_rows(after=sent, timeout=2) - sent if result["lines"] else None
        except TimeoutError:
            result["client_s"] = None
        results.append(result)
    page.close()
    return results


def journalctl(term: str) -> float:
    """journalctl --grep for the same newest lines a search's first window shows."""
    t0 = time.monotonic()
    subprocess.run(["journalctl", "-q", "--no-pager", "-r", "-n", str(ROWS * 3), "--case-sensitive=false",
                    "--grep", re.escape(term)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return time.monotonic() - t0


def startup(port: int, terms: tuple[str, ...]) -> dict:
    """A fresh server, a page opened the moment it listens: first lines, counts, RAM index."""
    server = Server(port, "auto")
    server.listening()
    page = Page(port)
    rows = page.first_rows()
    counted_at, counted = server.wait_line(r"counted: ")
    ram_at, ram = server.wait_line(r"RAM search (whole|full): ")
    out = {"first_lines_s": rows - server.launched, "first_lines_after_connect_s": rows - page.started,
           "counted_s": counted_at - server.launched, "counted": counted.split("counted: ")[1],
           "ram_s": ram_at - server.launched, "ram": ram.split("RAM search ")[1],
           "rss_mib": server.rss_mib(), "python": server.wait_line(r"Python \S+, GIL")[1].split("journal.py")[1].split(" Python ")[1]}
    page.close()

    month_ago = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")
    jump = Page(port, {"boot": "all", "at": month_ago})
    out["open_a_month_back_s"] = jump.first_rows() - jump.started
    jump.close()

    pages = [Page(port, {"boot": "all"}) for _ in range(10)]
    waits = [p.first_rows() - p.started for p in pages]
    out["ten_pages_first_lines_s"] = (min(waits), max(waits))
    out["rss_with_ten_pages_mib"] = server.rss_mib()
    for p in pages:
        p.close()
    out["searches"] = searches(server, terms)
    server.stop()
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--terms", nargs="+", default=list(TERMS))
    ap.add_argument("--port", type=int, default=7393)
    ap.add_argument("--json", type=Path)
    ap.add_argument("--ram-only", action="store_true", help="skip the scans and journalctl (minutes each)")
    args = ap.parse_args()
    terms = tuple(args.terms)

    ram = startup(args.port, terms)
    if args.ram_only:
        scan, baseline = [None] * len(terms), dict.fromkeys(terms)
    else:
        scan_server = Server(args.port + 1, "off")
        scan_server.listening()
        scan = searches(scan_server, terms)
        scan_server.stop()
        baseline = {term: journalctl(term) for term in terms}

    usage = subprocess.run(["journalctl", "--disk-usage"], capture_output=True, text=True).stdout.strip()
    print(f"# Journalist on {os.uname().nodename}: {usage}\n")
    print("| startup | |\n|---|---|")
    print(f"| page open → first lines, fresh process | {_ms(ram['first_lines_s'])} "
          f"({_ms(ram['first_lines_after_connect_s'])} after connecting) |")
    print(f"| counts for the pickers ready | {_ms(ram['counted_s'])} — {ram['counted']} |")
    print(f"| RAM index ready | {_ms(ram['ram_s'])} — {ram['ram']} |")
    print(f"| a link to a month back → its lines | {_ms(ram['open_a_month_back_s'])} |")
    lo, hi = ram["ten_pages_first_lines_s"]
    print(f"| ten pages at once → first lines | {_ms(lo)} … {_ms(hi)} |")
    (own, mapped), (own10, mapped10) = ram["rss_mib"], ram["rss_with_ten_pages_mib"]
    print(f"| server memory, its own | {own:.0f} MiB; with ten pages open {own10:.0f} MiB |")
    print(f"| journal files mapped (shared page cache) | {mapped:.0f} MiB; with ten pages {mapped10:.0f} MiB |")
    print(f"| Python | {ram['python']} |")
    print("\n| search (all boots, newest first) | RAM on | RAM off (scan) | journalctl --grep |")
    print("|---|---|---|---|")
    for r, s in zip(ram["searches"], scan):
        off = f"{_ms(s['server_ms'] / 1000)}, {s['read']:,} read" if s else "—"
        jc = _ms(baseline[r["term"]]) if baseline[r["term"]] is not None else "—"
        print(f"| `{r['term']}` | {_ms(r['server_ms'] / 1000)}, {r['lines']} lines, {r['read']:,} read "
              f"| {off} | {jc} |")
    if args.json:
        args.json.write_text(json.dumps({"ram": ram, "scan": scan, "journalctl": baseline, "disk": usage}, indent=2))


if __name__ == "__main__":
    main()
