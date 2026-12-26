# SPDX-License-Identifier: AGPL-3.0-only
"""RamIndex — the budget plan, a chunk's candidates, the jumps a search takes, and the same lines as a scan."""

from __future__ import annotations

import re
import sys
from array import array
from dataclasses import replace

import pytest
from systemd import journal

from gannet.vdom.server.scroll_ninja import Move, Tail
import journalist.ram_index as ram_index
from journalist.census import Frontiers
from journalist.load import IndexLoad, list_journal_files, read_last_time
from journalist.ram_index import ASCII_FOLDS, Budget, Chunk, Fill, IndexState, Pending, RamIndex, RamSearch, SearchView, describe_search_mode, plan_budget, read_ram_choice, compose_switch_label
from journalist.source import ALL_PRIORITIES, Query, ScanMeter, compile_grep_pattern, apply_query, read_window

GIB = 1 << 30
_ALL = Query(priorities=ALL_PRIORITIES, this_boot=False, picks=frozenset(), excludes=frozenset(), filtered=False, since_us=0,
             until_us=0, greps=(), grep_regex=False)


def _drain(gen):
    while True:
        try:
            next(gen)
        except StopIteration as done:
            return done.value


def test_auto_is_off_under_a_gib_and_a_64th_up_to_256_mib_otherwise():
    big = {"MemTotal": 32 * GIB, "MemAvailable": 20 * GIB}
    assert plan_budget("auto", big, None).bytes == 256 << 20
    assert plan_budget("auto", {"MemTotal": 2 * GIB, "MemAvailable": GIB}, None).bytes == 32 << 20, "a small VM gets some"
    assert plan_budget("auto", {"MemTotal": GIB // 2, "MemAvailable": GIB // 4}, None).bytes == 0, "a tiny one none"
    assert plan_budget("auto", big, GIB // 2).bytes == 0, "the service's cgroup is what it has"
    assert plan_budget("auto", {"MemTotal": 8 * GIB, "MemAvailable": 64 << 20}, None).bytes == 0, "nothing free"
    assert plan_budget("off", big, None).bytes == 0 and plan_budget("200", big, None).bytes == 200 << 20
    with pytest.raises(ValueError):
        plan_budget("lots", big, None)


def _chunk(*lines: tuple[str, int]) -> Chunk:
    pending = Pending()
    for text, us in lines:
        pending.add_line(text.encode(), us)
    return pending.seal()


def test_a_chunk_compresses_and_unpacks_to_its_lines():
    lines = [(f"pcscd[2556] {i:08} ../src/winscard_svc.c:357 Rejected unauthorized PC/SC client", 1_000_000 + i * 17)
             for i in range(5000)]
    chunk = _chunk(*lines)
    data, starts, times = chunk.unpack()
    assert chunk.nbytes * 8 < chunk.raw, "logs repeat: far smaller than their text"
    assert data[starts[42]:starts[43] - 1].decode() == lines[42][0] and list(times[:3]) == [1_000_000, 1_000_017, 1_000_034]


def test_a_chunks_candidates_are_every_line_the_pattern_matches_anchors_on_each_line():
    chunk = _chunk(("disk failed", 10), ("ok", 20), ("Failure ahead", 30), ("all fine\nfailed again", 40))
    assert list(chunk.find_candidate_times(re.compile("fail", re.I | re.M))) == [10, 30, 40]
    assert list(chunk.find_candidate_times(re.compile("^fail", re.I | re.M))) == [30, 40], "^ at each line's start, and inside one"
    across = re.compile(r"failed\s+ok|ok", re.I | re.M)
    assert list(chunk.find_candidate_times(across)) == [10, 20], "a match running into the next line hides nothing there"


def test_a_line_after_cyrillic_matches_at_its_own_time_and_case_folds_as_on_the_line():
    chunk = _chunk(("Диск ОШИБКА", 10), ("ok", 20), ("ошибка снова", 30))
    assert list(chunk.find_candidate_times(re.compile("ошибка", re.I | re.M))) == [10, 30]
    assert list(chunk.find_candidate_times(re.compile("^ok", re.I | re.M))) == [20], "offsets in characters, not bytes"


def test_ascii_folds_are_every_non_ascii_letter_ignorecase_matches_to_a_to_z():
    folding = {
        chr(c).encode()
        for c in range(128, sys.maxunicode + 1)
        if any(re.fullmatch(a, chr(c), re.I) for a in "abcdefghijklmnopqrstuvwxyz")
    }
    assert folding == set(ASCII_FOLDS)


def test_a_literal_ascii_term_is_searched_as_bytes_a_regex_or_cyrillic_one_as_str():
    def find_method(grep: str, regex: bool):
        hint = compile_grep_pattern(grep, regex)
        return RamSearch(re.compile(hint.pattern, hint.flags | re.M), None).find_chunk_times.func
    assert find_method("deploy check", False) is Chunk.find_literal_times
    assert find_method("a.b [x]", False) is Chunk.find_literal_times, "escaped punctuation is still a literal"
    assert find_method(r"deploy\.check", True) is Chunk.find_literal_times, "a typed regex that is a literal"
    assert find_method("a.b", True) is Chunk.find_candidate_times
    assert find_method(r"\w+", True) is Chunk.find_candidate_times
    assert find_method("ошибка", False) is Chunk.find_candidate_times


def test_a_literal_in_bytes_finds_the_lines_the_str_search_finds():
    lines = (("Диск fail", 10), ("ok", 20), ("deploy CHECK done", 40), ("снова deploy check", 30))
    chunk = _chunk(*lines)
    hint = re.compile(re.escape("deploy check"), re.I | re.M)
    assert list(RamSearch(hint, None).find_chunk_times(chunk)) == list(chunk.find_candidate_times(hint)) == [30, 40], "ascending, whatever the chunk's order"


def test_a_chunk_holding_a_kelvin_sign_is_searched_as_str_where_it_folds_to_k():
    chunk = _chunk(("ok", 10), ("\u212aernel panic", 20))
    hint = re.compile(re.escape("kernel"), re.I | re.M)
    assert list(RamSearch(hint, None).find_chunk_times(chunk)) == [20]


def test_candidates_come_from_every_chunk_nearest_first_each_way():
    index = RamIndex(Budget(GIB, "test"))
    index.add_chunk(_chunk(("boom", 50), ("calm", 60)))
    index.add_chunk(_chunk(("calm", 10), ("boom", 20), ("calm", 30)))
    index.add_chunk(_chunk(("boom", 90),))
    view = SearchView(index, (re.compile("boom"),))
    assert _drain(view.find_next_candidate(21)) == 50
    assert _drain(view.find_next_candidate(50)) == 50
    assert _drain(view.find_previous_candidate(49)) == 20
    assert _drain(view.find_next_candidate(91)) is None
    view.close()
    assert index.read_covered_span() == (0, 0), "no floor yet: nothing claimed held"
    index.set_read_floor(9)
    assert index.read_covered_span() == (9, 90)


def test_several_terms_give_the_nearest_candidate_of_any():
    index = RamIndex(Budget(GIB, "test"))
    index.add_chunk(_chunk(("TASK1234 start", 10), ("calm", 20), ("TASK333 start", 30), ("TASK1234 end", 40)))
    view = SearchView(index, (re.compile("TASK1234"), re.compile("TASK333")))
    assert _drain(view.find_next_candidate(11)) == 30
    assert _drain(view.find_next_candidate(31)) == 40
    assert _drain(view.find_previous_candidate(39)) == 30
    assert _drain(view.find_previous_candidate(29)) == 10


def test_readers_of_one_term_share_its_search_the_last_close_drops_it():
    index = RamIndex(Budget(GIB, "test"))
    index.add_chunk(_chunk(("TASK1234", 10), ("calm", 20)))
    first = SearchView(index, (re.compile("TASK1234", re.I),))
    second = SearchView(index, (re.compile("TASK1234", re.I), re.compile("TASK333", re.I)))
    assert first.searches[0] is second.searches[0] and len(index.searches) == 2
    assert first.searches[0].readers == 2
    first.close()
    assert len(index.searches) == 2 and second.searches[0].readers == 1, "still read by the second"
    assert _drain(second.find_next_candidate(0)) == 10
    second.close()
    assert index.searches == {}


def test_a_chunk_sealed_after_the_search_opened_is_searched_when_a_read_needs_it():
    index = RamIndex(Budget(GIB, "test"))
    index.add_chunk(_chunk(("calm", 10),))
    view = SearchView(index, (re.compile("late"),))
    index.add_chunk(_chunk(("late line", 50),))
    assert _drain(view.find_next_candidate(0)) == 50
    view.close()


def test_an_evicted_chunks_hits_leave_every_live_search():
    one = _chunk(("x" * 1000, 10))
    index = RamIndex(Budget(one.nbytes * 2 + 10, "test"))
    index.add_chunk(one)
    index.add_chunk(_chunk(("y" * 1000, 20)))
    view = SearchView(index, (re.compile("x"),))
    _drain(view.find_previous_candidate(100))
    assert sorted(view.searches[0].hits) == [0, 1], "both chunks searched"
    index.add_chunk(_chunk(("z" * 1000, 30)))
    assert 0 not in view.searches[0].hits and 1 in view.searches[0].hits, "the evicted chunk's hits gone"
    index.clear()
    assert view.searches[0].hits == {}
    view.close()


def test_appended_lines_past_the_budget_drop_the_oldest_chunk():
    one = _chunk(("x" * 1000, 10))
    index = RamIndex(Budget(one.nbytes * 2 + 10, "test"))
    index.add_chunk(one)
    index.add_chunk(_chunk(("y" * 1000, 20)))
    index.set_read_floor(5)
    index.add_chunk(_chunk(("z" * 1000, 30)))
    assert index.read_covered_span() == (10, 30) and index.state is IndexState.FULL, "held after the dropped chunk's newest line"
    index.set_read_floor(5)
    assert index.read_covered_span() == (10, 30), "the read floor under the evicted one: the evicted one bounds it"


def test_past_the_budget_the_oldest_lines_go_in_whatever_order_the_workers_sealed():
    """Parallel workers: the newest file's chunk sealed first, older ones after; the budget
    keeps the newest, the incoming chunk too when it is the oldest."""
    one = _chunk(("x" * 1000, 100))
    index = RamIndex(Budget(one.nbytes * 2 + 10, "test"))
    index.add_chunk(one)
    index.add_chunk(_chunk(("y" * 1000, 50)))
    index.add_chunk(_chunk(("z" * 1000, 70)))
    index.set_read_floor(10)
    assert index.read_covered_span() == (50, 100) and {c.hi for _, c in index._order} == {70, 100}
    index.add_chunk(_chunk(("w" * 1000, 20)))
    assert index.read_covered_span() == (50, 100) and {c.hi for _, c in index._order} == {70, 100}, "the oldest incoming one goes itself"


def test_the_switch_off_empties_it_stores_the_choice_and_the_label_shows_it(tmp_path, monkeypatch):
    monkeypatch.setattr(ram_index, "RAM_CHOICE_PATH", tmp_path / "ram-search")
    assert read_ram_choice(), "never chosen: on"
    index = RamIndex(Budget(GIB, "auto"))
    index.add_chunk(_chunk(("a", 10),))
    index.switch(False)
    assert not read_ram_choice() and not index.on
    index.clear()  # the indexer's part, on its thread
    assert index.used == 0 and index.read_covered_span() == (0, 0) and index.state is IndexState.OFF
    assert compose_switch_label(index, "UTC")[0] == "RAM off" and describe_search_mode(index, "UTC")[0] == "scan"
    index.switch(True)
    assert read_ram_choice() and index.on and compose_switch_label(index, "UTC")[0] == "RAM on 0 MiB"
    assert compose_switch_label(RamIndex(Budget(0, "off: 2.0 GiB of RAM in all")), "UTC")[0] == "RAM off"


def test_progress_is_the_share_of_the_journals_span_walked_back():
    index = RamIndex(Budget(GIB, "auto"))
    index.head_us, index.start_us = 0 + 1000, 2000
    assert index.measure_progress() == 0.0, "nothing held yet"
    index.add_chunk(_chunk(("a", 1750), ("b", 2000)))
    index.set_read_floor(1750)
    assert index.measure_progress() == 0.25
    index.state = IndexState.WHOLE
    assert index.measure_progress() == 1.0


def test_the_page_shows_scan_or_ram_and_how_much():
    assert describe_search_mode(None, "UTC")[0] == "scan"
    off = RamIndex(Budget(0, "off: 2.0 GiB of RAM in all"))
    assert describe_search_mode(off, "UTC") == ("scan", "Scan search: every line is read. RAM search off: 2.0 GiB of RAM in all.")
    index = RamIndex(Budget(GIB, "auto"))
    index.add_chunk(_chunk(("a", 1_700_000_000_000_000),))
    index.set_read_floor(1_700_000_000_000_000)
    label, detail = describe_search_mode(index, "UTC")
    assert label == "RAM 0 MiB…" and "since Nov 14 22:13" in detail and "of 1024 MiB" in detail


def test_a_search_with_ram_jumps_shows_the_lines_a_scan_shows():
    """The host's journal: a small index of its tail, a word from inside it searched in
    the time it holds — with and without the index, the same lines.
    A file not loaded can end inside the index's span: the search starts after it."""
    index = RamIndex(Budget(512 << 10, "test"))
    ends = {f: read_last_time(f) for f in list_journal_files()}
    files = dict(sorted(ends.items(), key=lambda item: item[1])[-4:])  # the newest four: enough to fill it
    newest = max(files.values())
    parts = []
    load = IndexLoad(files, newest, parts.append, index).start()
    load.join()
    frontiers = Frontiers(files, 0, newest)
    for part in parts:  # as the census takes them
        frontiers.apply_part(part)
        index.set_read_floor(frontiers.floor)
    lo, hi = index.read_covered_span()
    since = max([lo] + [end for path, end in ends.items() if path not in files])
    assert index.state is IndexState.FULL and since < hi
    inside = [c for _, c in index._order if c.lo > since]  # parallel workers: the floor can rise past chunks indexed
    chunk = inside[len(inside) // 2]
    text = chunk.unpack()[0].decode("utf-8", "replace")
    word = next(w for w in text[len(text) // 2:].split() if len(w) > 6 and w.isalpha())
    query = replace(_ALL, greps=(word,), since_us=since + 1, until_us=hi - 1)
    windows = []
    for meter in (ScanMeter(), ScanMeter(SearchView(index, (re.compile(re.escape(word), re.I),)))):
        reader = journal.Reader()
        try:
            apply_query(reader, query)
            tail = _drain(read_window(reader, Tail(query, 20), meter))
            up = _drain(read_window(reader, Move(query, tail.lines[0].cursor, -15, 20), meter)) if tail.lines else None
        finally:
            reader.close()
        windows.append(([line.cursor for line in tail.lines], up and [line.cursor for line in up.lines], meter))
    (scan_tail, scan_up, _), (ram_tail, ram_up, ram) = windows
    assert scan_tail and ram_tail == scan_tail and ram_up == scan_up, f"searching {word!r}"
    assert ram.jumps > 0 and ram.lines < windows[0][2].lines, "it jumped, and read fewer lines"
