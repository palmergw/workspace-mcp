"""latency.py CODE_DIR STORE_DIR INDEX_DB [N] — time searches with the workspace package in CODE_DIR (a checkout
of any version): STORE_DIR/queries.json one at a time, with each phase, then N (default 8) at once from threads.
Builds INDEX_DB on the first run. W=n searches in n processes (versions from 2.4.0). QUERIES=file reads the
queries from another file: a JSON list of plain query strings, or of [query, expected path] pairs, which also
reports where the expected page ranks."""
import inspect
import json
import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from workspace.store import Index, Store  # noqa: E402


def stats(v):
    v = sorted(v)
    return f"median {statistics.median(v):6.0f}  p90 {v[int(len(v) * .9)]:6.0f}  max {v[-1]:6.0f}"


def main():
    store = Path(sys.argv[2])
    w = int(os.environ.get("W", "0"))
    idx = Index(sys.argv[3], workers=w) if w else Index(sys.argv[3])
    if idx.head("b") is None:
        t = time.perf_counter()
        idx.refresh(Store("b", store), full=True)
        print("index built in", round(time.perf_counter() - t, 1), "s")
    qs = [q if isinstance(q, list) else [q, None]
          for q in json.loads(Path(os.environ.get("QUERIES") or store / "queries.json").read_text())]
    expected = all(q[1] for q in qs)
    timed = "timing" in inspect.signature(idx.search).parameters
    phases = []

    def one(q):
        t, tm = time.perf_counter(), {}
        paths = [h["path"] for h in idx.search(q[0], ["b"], limit=10, **({"timing": tm} if timed else {}))]
        phases.append(tm)
        return (time.perf_counter() - t) * 1000, paths.index(q[1]) + 1 if q[1] in paths else 99

    for q in qs[:4]:                                   # warm the page cache and the search processes
        one(q)
    phases.clear()
    seq = [one(q) for q in qs]
    print("1 at a time:", stats([m for m, _ in seq]),
          f" top1 {sum(r == 1 for _, r in seq)} top10 {sum(r <= 10 for _, r in seq)}" if expected else "")
    for k in sorted({k for p in phases for k in p}):
        print(f"   {k:9}", stats([p.get(k, 0) for p in phases]))
    n = int(sys.argv[4]) if len(sys.argv) > 4 else 8
    t = time.perf_counter()
    with ThreadPoolExecutor(n) as ex:
        par = list(ex.map(one, qs))
    print(f"{n} at a time:", stats([m for m, _ in par]),
          f" wall {time.perf_counter() - t:.1f}s against {sum(m for m, _ in seq) / 1000:.1f}s one at a time")
    idx.close() if hasattr(idx, "close") else None


if __name__ == "__main__":
    main()
