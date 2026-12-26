"""ram_index.Chunk's search steps, timed apart: decompress, decode, regex. Mode text: the str
search (find_candidate_times); bytes: the lowered messages, bytes.find (find_literal_times).
Arguments: <chunks.pkl> <threads> <text|bytes>."""
import pickle, re, sys, time
from array import array
from bisect import bisect_right
from compression import zstd
from concurrent.futures import ThreadPoolExecutor
from itertools import accumulate
chunks = pickle.load(open(sys.argv[1], "rb"))
threads = int(sys.argv[2])
mode = sys.argv[3]
pattern = re.compile(re.escape("zzqqxxnotthere"), re.I | re.M)
cost = {"unpack": 0.0, "decode": 0.0, "search": 0.0}
def one(c):
    t0 = time.perf_counter()
    data, lengths_z, steps_z = c
    lengths, steps = array("I"), array("q")
    lengths.frombytes(zstd.decompress(lengths_z)); steps.frombytes(zstd.decompress(steps_z))
    raw = zstd.decompress(data); starts = array("I", accumulate(lengths, initial=0))[:-1]
    t1 = time.perf_counter()
    if mode == "bytes":
        t2 = time.perf_counter()
        raw.lower().find(b"zzqqxxnotthere")
        return t1 - t0, 0.0, time.perf_counter() - t2, False
    text = raw.decode("utf-8", "replace")
    if len(text) != len(raw):
        chars, at = array("I"), 0
        ends = starts[1:].tolist() + [len(raw)]
        for b, e in zip(starts, ends):
            chars.append(at); at += len(raw[b:e].decode("utf-8", "replace"))
    t2 = time.perf_counter()
    pattern.search(text)
    t3 = time.perf_counter()
    return t1 - t0, t2 - t1, t3 - t2, len(text) != len(raw)
def steal():
    f = open("/proc/stat").readline().split()
    return int(f[8]), sum(int(x) for x in f[1:9])
pool = ThreadPoolExecutor(threads) if threads > 1 else None
for run in range(3):
  s0, a0 = steal()
  t = time.perf_counter()
  res = list(pool.map(one, chunks)) if pool else [one(c) for c in chunks]
  wall = time.perf_counter() - t
  s1, a1 = steal()
  gil = getattr(sys, "_is_gil_enabled", lambda: True)()
  print(f"run {run} steal {100*(s1-s0)/max(1,a1-a0):.1f}% ", end="")
  print(f"{mode} {sys.version.split()[0]} gil={gil} threads={threads}: wall {wall*1000:.0f} ms; cpu unpack {sum(r[0] for r in res)*1000:.0f} decode {sum(r[1] for r in res)*1000:.0f} search {sum(r[2] for r in res)*1000:.0f} ms; non-ascii chunks {sum(r[3] for r in res)}/{len(res)}")
