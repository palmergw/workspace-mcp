"""ranks.py CODE_DIR TRAP_STORE [QUERIES STORE_DIR...] — where the expected page ranks, with the workspace package
in CODE_DIR: the trap_cases.json queries on a gen_traps.py store and, optionally, [query, expected path] pairs on
your own stores (for example real agent searches, each with the page the agent read next)."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from workspace.store import Index, Store  # noqa: E402


def index(dirs):
    stores, idx = [Store(Path(d).name, Path(d)) for d in dirs], Index()
    for s in stores:
        idx.refresh(s, full=True)
    return idx, [s.name for s in stores]


def rank(idx, names, q, target):
    t = time.perf_counter()
    paths = [h["path"] for h in idx.search(q, names, limit=50)]
    return (paths.index(target) + 1 if target in paths else 99), (time.perf_counter() - t) * 1000


idx, names = index([sys.argv[2]])
for q, target in json.loads((Path(__file__).parent / "trap_cases.json").read_text()):
    r, ms = rank(idx, names, q, target)
    print(f"rank {r:2}  {ms:5.0f} ms  {q}")
if len(sys.argv) > 4:
    idx, names = index(sys.argv[4:])
    rr = [rank(idx, names, q, t)[0] for q, t in json.loads(Path(sys.argv[3]).read_text())]
    print(f"{len(rr)} queries: top1 {sum(r <= 1 for r in rr)}  top3 {sum(r <= 3 for r in rr)}  "
          f"top10 {sum(r <= 10 for r in rr)}  MRR {sum(1 / r for r in rr if r < 99) / len(rr):.3f}")
