"""Plain CPU: an interpreter loop, and the same bytes compressed by zstd; per thread count."""
import sys, time
from compression import zstd
from concurrent.futures import ThreadPoolExecutor
def loop(_):
    t = time.perf_counter(); n = 0
    for i in range(5_000_000): n += i & 7
    return time.perf_counter() - t
blob = bytes(range(256)) * 40000
def comp(_):
    t = time.perf_counter(); zstd.compress(blob, 3); return time.perf_counter() - t
for threads in (1, 4):
    for name, fn in (("py-loop 5M", loop), ("zstd 10MB", comp)):
        with ThreadPoolExecutor(threads) as pool:
            t = time.perf_counter(); per = list(pool.map(fn, range(threads))); wall = time.perf_counter() - t
        print(f"{name} threads={threads}: wall {wall*1000:.0f} ms, per task {min(per)*1000:.0f}-{max(per)*1000:.0f} ms")
