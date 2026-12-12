"""workspace-cli: undo agent work without an MCP client, and report pages that need gardening.

  python -m workspace.cli runs    --store S [--author A] [--limit 50]        recent runs: ID, author, commits, when
  python -m workspace.cli history --store S [--run ID|label] [--author A] [--path P]
  python -m workspace.cli revert  --store S (--run ID | --commits C [C ...]) [--yes]
  python -m workspace.cli garden  CLONE [--budget-kb 20] [--stale-days 120] [--json]
  python -m workspace.cli check   [--store S] [--write [--folder _checks]]     after a deploy: exit 0 if all pass
                                  [--stdio -- python -m workspace.server --stdio --store me=URL]
  python -m workspace.cli reviews --store S [--done KEY]                     what agents asked people to look at
  python -m workspace.cli import  EXPORT --store S [--into FOLDER] [--map a=b,...] [--drop x,y] [--batch 200]
                                  [--dry-run] [--yes]

runs/history/revert/reviews/import talk to the service over MCP as you: set WS_URL (default http://localhost:8080/mcp) and
WS_TOKEN (your gateway credential, or a direct token at home). revert lists what it will undo and asks first.
check tests a running service as you: health, auth, tools, a read and a search; with --write it also creates,
edits and reverts a page under --folder (two commits, no file left). With --stdio it starts that command and checks
it over stdin/stdout instead (a personal instance: no URL, no token).
garden reads a local clone and needs no service: pages over the size budget, stale `verified` dates, missing
titles, broken relative links, and [[wikilinks]] that match no page title, alias or file name (or no heading). A scheduled gardener agent runs it and fixes what it finds.
"""
from __future__ import annotations

import argparse, asyncio, json, os, re, sys, time
from pathlib import Path

from . import __version__
from .store import WIKILINK, heading_anchors, line_endings, parse_frontmatter


def with_client(fn):
    """Run async fn(client) in one MCP session with the service at WS_URL, as WS_TOKEN."""
    import httpx2 as httpx
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.types import Implementation
    url = os.environ.get("WS_URL", "http://localhost:8080/mcp")
    tok = os.environ.get("WS_TOKEN")
    if not tok:
        sys.exit("set WS_TOKEN")

    async def go():
        http = httpx.AsyncClient(headers={"Authorization": f"Bearer {tok}"}, timeout=60)
        async with Client(streamable_http_client(url, http_client=http),
                          client_info=Implementation(name="workspace-cli", version=__version__)) as c:
            return await fn(c)
    return asyncio.run(go())


def call(tool: str, args: dict) -> dict:
    async def one(c):
        r = await c.call_tool(tool, args)
        text = r.content[0].text
        if r.is_error:
            sys.exit(f"{tool}: {text}")
        return json.loads(text)
    return with_client(one)


def cmd_runs(a):
    commits = call("history", {"store": a.store, "author": a.author, "limit": 200})["commits"]
    runs: dict[str, dict] = {}
    for c in commits:
        if c["run"]:
            r = runs.setdefault(c["run"], {"run": c["run"], "author": c["author"], "client": c["client"],
                                           "commits": 0, "last": c["time"], "first": c["time"]})
            r["commits"] += 1
            r["first"] = c["time"]
    for r in list(runs.values())[:a.limit]:
        print(f"{r['run']:<40} {r['author']:<28} {r['commits']:>3} commits  {r['first'][:16]} .. {r['last'][:16]}")


def cmd_history(a):
    args = {"store": a.store, "limit": a.limit}
    for k in ("run", "author", "path"):
        if getattr(a, k):
            args[k] = getattr(a, k)
    for c in call("history", args)["commits"]:
        print(f"{c['commit']}  {c['time'][:16]}  {c['author']:<24} {c['run'] or '-':<28} {c['summary']}")


def cmd_revert(a):
    if bool(a.run) == bool(a.commits):
        sys.exit("give --run or --commits")
    if a.run:
        if "~" not in a.run:
            sys.exit("give the run ID (label~abc123); `runs` lists them")
        todo = call("history", {"store": a.store, "run": a.run, "limit": 200})["commits"]
    else:
        todo = [c for c in call("history", {"store": a.store, "limit": 200})["commits"]
                if any(c["commit"].startswith(x[:12]) for x in a.commits)]
    if not todo:
        sys.exit("nothing to revert")
    print(f"Will revert {len(todo)} commit(s) in {a.store}:")
    for c in todo:
        print(f"  {c['commit']}  {c['time'][:16]}  {c['author']}  {c['summary']}")
    if not a.yes and input("Revert these? [y/N] ").strip().lower() != "y":
        sys.exit("not reverted")
    r = call("revert", {"store": a.store, **({"run": a.run} if a.run else {"commits": a.commits})})
    print(f"reverted as {r['commit']}")


def cmd_reviews(a):
    if a.done:
        r = call("reviews", {"store": a.store, "done": a.done})
        print(f"marked {r['key']} reviewed ({r['commit']})")
        return
    r = call("reviews", {"store": a.store})
    for q in r["requests"]:
        print(f"{q['key']}  {q['who']}  {(q['requested'] or '')[:16]}")
        for n in q["notes"]:
            print(f"    check: {n}")
        if q.get("compare"):
            print(f"    changes: {q['compare']}")
        for pg in q["pages"]:
            print(f"    page: {pg.get('url_latest') or pg['path']}")
    for pr in r["proposals"]:
        print(f"{pr['branch']}  {pr['who']}  {pr['updated'][:16]}  proposal" +
              (f"\n    {pr['pull_request']}" if pr.get("pull_request") else ""))
    if not (r["requests"] or r["proposals"]):
        print("nothing to review")
    else:
        print(f"\n{len(r['requests'])} request(s), {len(r['proposals'])} proposal(s). "
              f"Mark one done: reviews --store {a.store} --done KEY")


def split_command(cmd: str, windows: bool = os.name == "nt") -> list[str]:
    """A command line as one string -> argv. On Windows shlex keeps quote characters (posix=False, so that
    backslashes survive), so a quoted path such as "C:/Program Files/Python313/python.exe" loses its quotes here."""
    import shlex
    if not windows:
        return shlex.split(cmd)
    return [t[1:-1] if len(t) > 1 and t[0] == t[-1] and t[0] in "\"'" else t for t in shlex.split(cmd, posix=False)]


def stdio_command(stdio: str, rest: list[str]) -> list[str]:
    """check --stdio -- CMD ARGS... (the command as separate arguments: no quoting rules), or --stdio "CMD ARGS"."""
    rest = rest[1:] if rest[:1] == ["--"] else rest
    cmd = rest or (split_command(stdio) if stdio else [])
    if not cmd:
        sys.exit('give the command: check --stdio -- python -m workspace.server --stdio --store me=URL')
    return cmd


def http_checks(url: str, ok, wait: float = 900):
    """What only the HTTP service has: its health endpoints, and refusing a caller without a credential. A service
    still on its first sync is waited for (up to `wait` seconds), with its progress shown."""
    import httpx2 as httpx
    base = url.rsplit("/mcp", 1)[0]
    with httpx.Client(timeout=20) as h:
        try:
            ok("/livez", h.get(base + "/livez").status_code == 200)
        except httpx.HTTPError as e:
            sys.exit(f"FAIL  cannot reach {base}: {e}")
        r, end, shown = h.get(base + "/healthz"), time.monotonic() + wait, 0.0
        while r.text.startswith("syncing") and time.monotonic() < end:
            if time.monotonic() - shown >= 10:
                print("WAIT  first sync: " + "; ".join(r.text.strip().split("\n")[1:])[:200], flush=True)
                shown = time.monotonic()
            time.sleep(2)
            r = h.get(base + "/healthz")
        ok("/healthz", r.status_code == 200 and r.text.strip() == "ok", r.text.strip()[:160])
        r = h.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"Accept": "application/json, text/event-stream"})
        ok("no credential is refused", r.status_code in (401, 403), f"HTTP {r.status_code}")


def cmd_check(a):
    import httpx2 as httpx
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.types import Implementation
    fails = []

    def ok(name, cond, detail=""):
        print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))
        if not cond:
            fails.append(name)

    if a.stdio is not None:
        from mcp.client.stdio import StdioServerParameters, stdio_client
        cmd = stdio_command(a.stdio, a.command)
        transport = lambda: stdio_client(StdioServerParameters(command=cmd[0], args=cmd[1:], env=dict(os.environ)))
    else:
        url = os.environ.get("WS_URL", "http://localhost:8080/mcp")
        tok = os.environ.get("WS_TOKEN") or sys.exit("set WS_TOKEN")
        transport = lambda: streamable_http_client(url, http_client=httpx.AsyncClient(
            headers={"Authorization": f"Bearer {tok}"}, timeout=60))
        http_checks(url, ok, a.wait)

    async def go():
        async with Client(transport(), client_info=Implementation(name="workspace-check", version=__version__)) as c:
            async def tool(name, args):
                r = await c.call_tool(name, args)
                text = r.content[0].text
                return (None, json.loads(text)) if not r.is_error else (text, None)

            names = {t.name for t in (await c.list_tools()).tools}
            want = {"stores", "search", "read", "list", "edit", "create", "delete", "history", "revert"}
            ok("tools listed", want <= names, ", ".join(sorted(want - names)))
            err, out = await tool("stores", {})
            end, shown = time.monotonic() + a.wait, 0.0
            while time.monotonic() < end and (err and "starting" in err or any(
                    "syncing" in s for s in (out or {}).get("stores") or [])):
                if time.monotonic() - shown >= 10:
                    print("WAIT  first sync: " + (err or "; ".join(s["syncing"] for s in out["stores"]
                                                                  if "syncing" in s))[:200], flush=True)
                    shown = time.monotonic()
                await asyncio.sleep(2)
                err, out = await tool("stores", {})
            stores = (out or {}).get("stores") or []
            ok("stores", bool(stores), err or f"{len(stores)} store(s)")
            st = next((s for s in stores if s["store"] == a.store), None) if a.store else \
                next((s for s in stores if s["writable"]), stores[0] if stores else None)
            if not st:
                return ok("store found", False, a.store or "none")
            name = st["store"]
            err, out = await tool("list", {"store": name})
            files = (out or {}).get("files") or []
            ok(f"list {name}", bool(files), err or f"{len(files)} file(s)")
            if files:
                f = files[0]
                err, out = await tool("read", {"store": name, "path": f["path"]})
                ok(f"read {f['path']}", not err and out.get("revision"), err or "")
                words = re.findall(r"[A-Za-z]{4,}", f.get("title") or f["path"])[:4]
                if words:
                    err, out = await tool("search", {"query": " ".join(words), "stores": [name], "limit": 5})
                    paths = [h["path"] for h in (out or {}).get("hits", [])]
                    ok("search finds a page by its title", f["path"] in paths, err or " ".join(words))
            if not a.write:
                return
            if not st["writable"]:
                return ok(f"{name} is writable (for --write)", False, st.get("read_only") or st.get("error") or "")
            path = f"{a.folder.strip('/')}/check-{time.strftime('%Y%m%d-%H%M%S')}.md"
            err, c1 = await tool("create", {"store": name, "path": path, "run": "deploy-check",
                                            "content": "---\ntitle: Deploy check\n---\n\n# Deploy check\n\nalpha\nbeta\n"})
            ok("create", not err, err or path)
            if err:
                return
            run = c1["run"]
            err, e = await tool("edit", {"store": name, "path": path, "revision": c1["revision"], "run": run,
                                         "edits": [{"old": "alpha", "new": "ALPHA"}, {"old": "beta", "new": "BETA"}]})
            ok("edit (two changes, one commit)", not err, err or "")
            err, rv = await tool("revert", {"store": name, "run": run})
            ok("revert the run", not err, err or f"{len(rv.get('reverted', []) if rv else [])} commit(s)")
            err, _ = await tool("read", {"store": name, "path": path})
            ok("page gone after revert", bool(err))
    asyncio.run(go())
    print(f"\n{'all checks passed' if not fails else f'{len(fails)} failed: ' + ', '.join(fails)}")
    sys.exit(1 if fails else 0)


# ---- import --------------------------------------------------------------------------------------------------

UNKNOWN_SYNTAX = [("':::' block", re.compile(r"^\s*:::+\s*[\w-]")), ("{{macro}}", re.compile(r"\{\{[^}]+\}\}")),
                  ("![[embed]]", re.compile(r"!\[\[[^\]]+\]\]")), ("{% tag %}", re.compile(r"\{%.*?%\}")),
                  ("<iframe>", re.compile(r"<iframe\b", re.I)), ("dataview query", re.compile(r"^```dataview"))]
DATE_LIKE = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[T ][\d:.]+(?:Z|[+-]\d{2}:?\d{2})?)?")


def _date(v):
    """A date, datetime or ISO-ish date string -> 'YYYY-MM-DD'; anything else unchanged."""
    import datetime
    if isinstance(v, (datetime.date, datetime.datetime)):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, str):
        m = DATE_LIKE.fullmatch(v.strip())
        if m:
            return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return v


def prepare_import(root: Path, rename: dict[str, str], drop: set[str], into: str = "") -> dict:
    """Plan an import from a folder of markdown with frontmatter: what to create (path -> content), and what to
    report: files skipped (not markdown, or holding what looks like a secret), syntax this store doesn't render,
    folder pages moved to <folder>/index.md."""
    import yaml
    from .store import FRONTMATTER, find_secrets
    plan = {"pages": {}, "skipped": [], "secrets": [], "syntax": [], "moved": []}
    files = sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()
                   and not any(part.startswith(".") for part in p.relative_to(root).parts))
    for f in files:
        rel = f.relative_to(root).as_posix()
        if f.suffix.lower() != ".md":
            plan["skipped"].append({"path": rel, "why": "not markdown"})
            continue
        target = rel
        if f.with_suffix("").is_dir() and not (f.with_suffix("") / "index.md").exists():
            target = rel[:-3] + "/index.md"                     # a folder's own page
            plan["moved"].append({"from": rel, "to": target})
        text = f.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        m = FRONTMATTER.match(text)
        if m:
            try:
                fm = yaml.safe_load(m.group(1))
            except yaml.YAMLError as e:
                plan["skipped"].append({"path": rel, "why": f"frontmatter is not valid YAML ({str(e).splitlines()[0]})"})
                continue
            if isinstance(fm, dict):
                fm = {rename.get(k, k): _date(v) for k, v in fm.items() if k not in drop}
                body = text[m.end():]
                text = ("---\n" + yaml.safe_dump(fm, sort_keys=False, allow_unicode=True, width=1000) + "---\n"
                        if fm else "") + body
        kinds = find_secrets(text)
        if kinds:
            plan["secrets"].append({"path": rel, "kinds": kinds})
            continue
        found = {}
        for n, line in enumerate(text.split("\n"), 1):
            for name, rx in UNKNOWN_SYNTAX:
                if rx.search(line):
                    found.setdefault(name, n)
        for name, line in found.items():
            plan["syntax"].append({"path": rel, "syntax": name, "first_line": line})
        plan["pages"][(into.strip("/") + "/" if into.strip("/") else "") + target] = text if text.endswith("\n") \
            else text + "\n"
    return plan


def _unpack(src: Path, dest: Path) -> Path:
    """A zip export, unpacked with every name checked to stay inside dest; or a folder as is."""
    import zipfile
    if src.is_dir():
        return src
    with zipfile.ZipFile(src) as z:
        for info in z.infolist():
            out = (dest / info.filename).resolve()
            if not str(out).startswith(str(dest.resolve()) + os.sep) and out != dest.resolve():
                sys.exit(f"refusing {src}: {info.filename!r} would land outside the import folder")
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                continue                                  # a symlink: never followed or imported
            if info.is_dir():
                out.mkdir(parents=True, exist_ok=True)
            else:
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(z.read(info))
    return dest


def cmd_import(a):
    import tempfile
    rename = dict(kv.split("=", 1) for kv in filter(None, (a.map or "").split(",")))
    drop = set(filter(None, (a.drop or "").split(",")))
    with tempfile.TemporaryDirectory(prefix="ws-import-") as tmp:
        plan = prepare_import(_unpack(Path(a.export), Path(tmp)), rename, drop, a.into or "")
    for m in plan["moved"]:
        print(f"folder page   {m['from']} -> {m['to']} (relative links to it need updating; garden lists them)")
    for x in plan["syntax"]:
        print(f"not rendered  {x['path']}: {x['syntax']} (first at line {x['first_line']}), kept as is")
    for x in plan["skipped"]:
        print(f"skipped       {x['path']}: {x['why']}")
    for x in plan["secrets"]:
        print(f"NOT IMPORTED  {x['path']}: looks like it holds a secret ({', '.join(x['kinds'])}); remove it and "
              f"import the page again")
    print(f"\n{len(plan['pages'])} page(s) to import into {a.store}"
          + (f"/{a.into.strip('/')}" if a.into else "") + f", {len(plan['secrets'])} held back for secrets, "
          f"{len(plan['skipped'])} skipped")
    if a.dry_run or not plan["pages"]:
        return
    if not a.yes and input("Import these as one run? [y/N] ").strip().lower() != "y":
        sys.exit("not imported")
    run, done, failed = f"import-{time.strftime('%Y%m%d')}", 0, []

    pages, a.batch = list(plan["pages"].items()), max(1, min(a.batch, 500))

    async def go(c):
        nonlocal run, done
        for i in range(0, len(pages), a.batch):
            batch = [{"path": p, "content": t} for p, t in pages[i:i + a.batch]]
            r = await c.call_tool("create", {"store": a.store, "files": batch, "run": run})
            if r.is_error:
                failed.extend((f["path"], r.content[0].text) for f in batch)
                continue
            out = json.loads(r.content[0].text)
            run, done = out.get("run", run), done + len(out["created"])
            failed.extend((x["path"], x["error"]) for x in out["refused"])
    with_client(go)
    for path, err in failed:
        print(f"failed        {path}: {err}")
    print(f"imported {done} page(s) as run {run}" + (f"; {len(failed)} failed" if failed else "") +
          f". Undo it all: revert --store {a.store} --run {run}")
    if failed:
        sys.exit(1)


LINK = re.compile(r"\]\(([^)#\s]+\.md)(?:#[^)]*)?\)")


def wikilink_names(root: Path) -> tuple[dict[str, str], dict[str, set[str]]]:
    """For [[wikilinks]]: lower-cased frontmatter title, then aliases, then file name -> page; and each page's
    headings and their anchors (lower-cased)."""
    names, by_stem, pages = {}, {}, {}
    for f in sorted(root.rglob("*.md")):
        rel = f.relative_to(root).as_posix()
        if rel.startswith(".git/") or f.is_symlink():
            continue
        text = f.read_bytes().decode("utf-8", "replace")      # as stored: read_text would turn CRLF into LF
        fm = parse_frontmatter(text)
        pages[rel] = {h.lower() for sec, a in heading_anchors(text) for h in (sec["heading"], a)}
        if fm.get("title"):
            names.setdefault(str(fm["title"]).strip().lower(), rel)
        aliases = fm.get("aliases")
        for al in ([aliases] if isinstance(aliases, str) else aliases or []):
            by_stem.setdefault(str(al).strip().lower(), rel)
        by_stem.setdefault(f.stem.lower(), rel)
    return {**by_stem, **names}, pages


def garden(root: Path, budget_kb: float = 20, stale_days: int = 120) -> list[dict]:
    out, now = [], time.time()
    names, pages = wikilink_names(root)
    for f in sorted(root.rglob("*.md")):
        rel = f.relative_to(root).as_posix()
        if rel.startswith(".git/") or f.is_symlink():
            continue
        text = f.read_bytes().decode("utf-8", "replace")      # as stored: read_text would turn CRLF into LF
        fm = parse_frontmatter(text)
        size = len(text.encode())
        if size > budget_kb * 1024:
            out.append({"path": rel, "issue": "over budget", "detail": f"{size / 1024:.1f} KB > {budget_kb:g} KB"})
        v = fm.get("verified")
        if v:
            try:
                age = (now - time.mktime(time.strptime(str(v)[:10], "%Y-%m-%d"))) / 86400
                if age > stale_days and fm.get("status") not in ("retired", "archived"):
                    out.append({"path": rel, "issue": "stale", "detail": f"verified {str(v)[:10]}, {int(age)} days ago"})
            except ValueError:
                out.append({"path": rel, "issue": "bad verified date", "detail": str(v)})
        if line_endings(text) == "mixed":
            out.append({"path": rel, "issue": "mixed line endings",
                        "detail": f"{text.count(chr(13) + chr(10))} CRLF and "
                                  f"{text.count(chr(10)) - text.count(chr(13) + chr(10))} LF line breaks"})
        if not fm.get("title") and not re.search(r"^# ", text, re.M):
            out.append({"path": rel, "issue": "no title", "detail": "no frontmatter title and no # heading"})
        for target in LINK.findall(text):
            if "://" in target:
                continue
            dest = (f.parent / target).resolve()
            if not dest.exists():
                out.append({"path": rel, "issue": "broken link", "detail": target})
        for m in WIKILINK.finditer(text):
            title, heading = m.group(1).strip(), (m.group(2) or "").strip()
            target = names.get(title.lower())
            if not target:
                out.append({"path": rel, "issue": "unresolved wikilink", "detail": m.group(0)})
            elif heading and heading.lower() not in pages[target]:
                out.append({"path": rel, "issue": "wikilink to a missing heading",
                            "detail": f"{m.group(0)} -> {target}"})
    return out


def cmd_garden(a):
    rows = garden(Path(a.clone), a.budget_kb, a.stale_days)
    if a.json:
        print(json.dumps(rows, indent=1))
        return
    for r in rows:
        print(f"{r['issue']:<18} {r['path']:<70} {r['detail']}")
    print(f"\n{len(rows)} issue(s)")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="workspace-cli", description=__doc__.split("\n")[0])
    from . import __version__
    ap.add_argument("--version", action="version", version=f"workspace-mcp {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("runs"); p.add_argument("--store", required=True); p.add_argument("--author")
    p.add_argument("--limit", type=int, default=50); p.set_defaults(fn=cmd_runs)
    p = sub.add_parser("history"); p.add_argument("--store", required=True)
    for k in ("run", "author", "path"):
        p.add_argument(f"--{k}")
    p.add_argument("--limit", type=int, default=30); p.set_defaults(fn=cmd_history)
    p = sub.add_parser("revert"); p.add_argument("--store", required=True); p.add_argument("--run")
    p.add_argument("--commits", nargs="+"); p.add_argument("--yes", action="store_true"); p.set_defaults(fn=cmd_revert)
    p = sub.add_parser("garden"); p.add_argument("clone"); p.add_argument("--budget-kb", type=float, default=20)
    p.add_argument("--stale-days", type=int, default=120); p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_garden)
    p = sub.add_parser("import"); p.add_argument("export", help="a .zip export or a folder of markdown")
    p.add_argument("--store", required=True); p.add_argument("--into", help="folder in the store to import under")
    p.add_argument("--map", help="rename frontmatter fields: old=new,...")
    p.add_argument("--drop", help="frontmatter fields to drop: a,b,...")
    p.add_argument("--batch", type=int, default=200, help="pages per commit (at most 500)")
    p.add_argument("--dry-run", action="store_true"); p.add_argument("--yes", action="store_true")
    p.set_defaults(fn=cmd_import)
    p = sub.add_parser("reviews"); p.add_argument("--store", required=True); p.add_argument("--done")
    p.set_defaults(fn=cmd_reviews)
    p = sub.add_parser("check"); p.add_argument("--store"); p.add_argument("--write", action="store_true")
    p.add_argument("--wait", type=float, default=900, metavar="SECONDS",
                   help="how long to wait for a service still on its first sync (default 900)")
    p.add_argument("--folder", default="_checks")
    p.add_argument("--stdio", nargs="?", const="", metavar="COMMAND",
                   help="start a personal instance and check it over stdio: --stdio -- CMD ARGS... (or one quoted "
                        "string)")
    p.add_argument("command", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_check)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
