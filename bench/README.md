# Benchmarks

Tools for measuring search speed and checking ranking against another version. They aren't part of the image or
the tests. Each script takes a `CODE_DIR`, a checkout of the version to measure (`git worktree add /tmp/v230
v2.3.0`), so two versions run on the same stores.

| Script | What it does |
|---|---|
| `gen_prose.py DIR` | 16,000 pages of prose with a Zipf vocabulary, plus `DIR/queries.json`: 64 agent-style queries with the page each came from |
| `gen_traps.py DIR` | 16,000 support-style pages with planted ranking traps; `trap_cases.json` has each trap query and the page that should win |
| `latency.py CODE_DIR STORE_DIR INDEX_DB [N]` | Per-search time one at a time (with each phase) and N at once; `W=n` uses n search processes; `QUERIES=file` for queries other than `STORE_DIR/queries.json` |
| `top10.py CODE_DIR QUERIES OUT STORE_DIR...` | Every query's top 10 with path, heading, `matched` and `missing`, as JSON |
| `diff_top10.py A.json B.json` | The queries whose top 10 differ between two `top10.py` runs |
| `ranks.py CODE_DIR TRAP_STORE [QUERIES STORE_DIR...]` | Where the expected page ranks: the traps, and your own `[query, path]` pairs |
| `writes.py CODE_DIR` | Write contention on a throwaway store with a slow remote (`DELAY`, default 0.75 s): sections of one page, log appends, creates, and read latency meanwhile |
| `e2e.sh STORE_DIR [WORKERS]` | The image under 1 and 8 MCP clients (`e2e.py`); per-search time from the audit log and memory per process |

The generated stores are a relative check: compare two versions, or one setting against another, on the same
store. They understate what a search costs in real use. On a real store of about 16,000 pages with real agent
queries, a search cost 2.5 to 5 times what `gen_prose.py` measures, mostly in `match`. For absolute numbers, run
`latency.py` on your own store with a list of real queries (`QUERIES=queries.json`, plain strings or
`[query, expected path]` pairs; keep it outside the repo).

Run them with the dev requirements, from the repo root:

```bash
uv run --no-project --with-requirements requirements-dev.txt python bench/gen_prose.py /tmp/prose
```

```bash
W=8 uv run --no-project --with-requirements requirements-dev.txt python bench/latency.py . /tmp/prose /tmp/prose.db
```

A ranking change should leave `diff_top10.py` empty on the prose queries and on real queries from your own
stores (keep those outside the repo), unless the change means to move them.
