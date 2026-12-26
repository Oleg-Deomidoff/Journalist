"""Fills a RamIndex from this host's journal as the census does and pickles its chunks, for
bench_ram_chunks.py: python -m scripts.dump_ram_chunks <out.pkl>."""
import pickle, sys
from journalist.census import Frontiers
from journalist.load import IndexLoad, list_journal_files, read_last_time
from journalist.ram_index import Budget, RamIndex
index = RamIndex(Budget(1 << 30, "prof"))
ends = {f: read_last_time(f) for f in list_journal_files()}
IndexLoad(ends, max(ends.values()), lambda p: None, index).start().join()
chunks = [(c.data, c.lengths, c.steps) for _, c in index._order]
pickle.dump(chunks, open(sys.argv[1], "wb"))
lines, raw = index.count_totals()
print(len(chunks), "chunks", lines, "lines", raw >> 20, "MiB raw", sum(len(c[0]) for c in chunks) >> 20, "MiB compressed data,", index.used >> 20, "MiB used")
