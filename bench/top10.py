"""top10.py CODE_DIR QUERIES OUT STORE_DIR... — every query's top 10 (path, heading, matched, missing) with the
workspace package in CODE_DIR, as JSON. Run it for two versions and diff the files to check that a change leaves
ranking alone. QUERIES is a JSON list of queries, or of [query, expected path] pairs; the stores are indexed in
memory, named after their folders."""
import json
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from workspace.store import Index, Store  # noqa: E402

stores = [Store(Path(d).name, Path(d)) for d in sys.argv[4:]]
idx = Index()
for s in stores:
    idx.refresh(s, full=True)
out = {}
for q in json.loads(Path(sys.argv[2]).read_text()):
    q = q[0] if isinstance(q, list) else q
    try:
        out[q] = [(h["path"], h["heading"], h.get("matched"), h.get("missing"))
                  for h in idx.search(q, [s.name for s in stores], limit=10)]
    except Exception as e:                              # a query one version refuses is a difference too
        out[q] = repr(e)
Path(sys.argv[3]).write_text(json.dumps(out, indent=0))
print(len(out), "queries")
