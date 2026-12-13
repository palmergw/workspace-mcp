"""workspace-mcp: the MCP front door to the knowledge stores (git repos of markdown).

Access control lives upstream. An MCP gateway decides who may reach the service and which tools each caller may
use; every caller the service accepts sees every store. See auth.py for how callers are identified, and
registry.py for where stores come from. Full reference: ../README.md.

Config (environment):
  WS_DATA              data dir: clones, search index, git HOME, known_hosts, instance lock. Default /data
  WS_REGISTRY          store registry: a git URL (url[#branch]) or a local path. See registry.py
  WS_STORES            name=git-url[#branch];...  stores without a registry (merged with it; the registry wins)
  WS_INSTANCE          this instance's name: agents see it, and it serves only registry entries with this
                       `instance` (default 'default'; 'personal' under --stdio)
  WS_USER, WS_USER_EMAIL  --stdio: who writes are attributed to (default: git's user.name and user.email)
  WS_TOKEN_<NAME>      direct client token; <name> lower-cased, '_' -> '-', is the identity
  WS_CALLERS           folder of caller files (<name>.yaml: token_sha256), reread every sync; default: the
                       registry's callers/ folder. Adds and revokes direct callers without a redeploy
  WS_GATEWAY_TOKEN_<NAME>  gateway token; the gateway names the user in WS_USER_HEADER (x-workspace-user)
                       and may name the client in WS_CLIENT_HEADER (x-workspace-client)
  WS_JWT_JWKS_URL, WS_JWT_ISSUER, WS_JWT_AUDIENCE   accept gateway-signed JWTs; WS_JWT_USER_CLAIM (sub)
  WS_GITHUB_APP_ID, WS_GITHUB_APP_KEY_B64, WS_GITHUB_API_URL   git over https with App installation tokens
  WS_GIT_SSH_KEY_B64[_<STORE>]  git over ssh with a deploy key per store (home)
  WS_ALLOWED_HOSTS     comma list of Host headers accepted (DNS-rebinding protection). Default: localhost only
  WS_MAX_CHARS         size cap for a read result, in bytes of its JSON (default 18000: Copilot CLI moves a
                       tool result over 20 KB to a file and shows its model a short preview)
  WS_MAX_CHARS_CLIENT  per-client caps, client=bytes,...: the first whose name is part of the caller's client
                       name (case ignored) wins, e.g. "copilot=12000,claude-code=40000"
  WS_LARGE_FILES       file count from which a store is 'large' (default 2000; calibrate)
  WS_SYNC_SECONDS      how often to pull every store (default 60)
  WS_HEALTH_MAX_AGE    seconds since a store's last good sync before /healthz fails (default max(300, 5 x sync))
  WS_GC_HOURS          hours between `git gc` of each clone (default 24)
  WS_SEARCH_WORKERS    processes that run searches, started as searches overlap (default: CPUs, at most 8;
                       0 under --stdio). 0 searches in the request's thread: searches then run one at a time.
                       Start the service as `python -m workspace` (the image does) so they don't load the server
  WS_MUST_MAX_CHARS    size cap for one page's '## Must' section copied into the instructions (default 1500)
  WS_INSTRUCTIONS_MAX_CHARS  cap for all of it; stores past the cap are summarised (default 12000)
  WS_RULES_DELIVERY    where stores' rules reach agents: instructions, first-call or both (default both). Some
                       clients drop server instructions (see docs/operations.md), so by default the rules also
                       come back with each caller and client's first tool call

Server instructions = BASE_INSTRUCTIONS + one block per store from its store.yaml (purpose, conventions, rules).
A 'full' store's block carries the '## Must' sections of its conventions and rules pages; a 'summary' store gets
one line, and its rules come back with the caller's first call that names it. With WS_RULES_DELIVERY=both (the
default) or first-call, the full stores' rules also come back with a caller and client's first call of any tool.
Rebuilt after every sync and write, so a change reaches new clients within WS_SYNC_SECONDS.
"""
from __future__ import annotations

import argparse, base64, dataclasses, getpass, json, logging, os, re, secrets, subprocess, sys, threading, time, \
    urllib.parse
from pathlib import Path
from typing import Callable

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.responses import JSONResponse, PlainTextResponse

from . import __version__
from .auth import Auth, JwtConfig
from .registry import GitHubApp, StoreSpec, decode_key, load_callers, load_registry, parse_ws_stores
from .store import Identity, Index, Stale, Store, StoreError, apply_edit, heading_anchors, json_size, read_view

log = logging.getLogger("workspace-mcp")
audit = logging.getLogger("workspace-mcp.audit")
VERSION = __version__

BASE_INSTRUCTIONS = """Knowledge for agents and people: facts, state and why, gotchas, runbooks, decisions.
Stores are git repos of markdown. `stores` lists this server's stores with kind (workspace = writable, mirror =
read-only), protected folders, size class, purpose, and where its conventions and rules live. Other knowledge
servers may be connected too, each with its own stores: search the one whose stores cover the topic. Tools take
`store=`; a server with one store uses it when you leave store out.
- Find: `search` (ranked keywords; plain words are fine, "quoted phrases" too; pages with every word first,
  and each hit lists the words it `matched` and is `missing`). One hit per page. Narrow with
  `stores`, `path` (a folder), `filters` (frontmatter: a value, a list, or {"after": .., "before": ..}) and
  `changed_after`/`changed_before`. With no `stores`, it searches the default ones. To look a page up by a field
  (an ID, number or alias), give `filters` and no words.
- Read: `read` a whole file, one section (heading=) or a line range (lines='40-80'). Note the revision.
- Links: results carry `url` (that revision, at that spot) and `url_latest`. Give people the link when you point
  them at a page, instead of pasting the page. When a person gives you a link (or store:path#Heading), pass it
  as `url` to read or edit: it opens the page at that section or those lines.
- Change: `edit` replaces exact text that must occur once (narrow with heading= or lines=), and needs the
  revision you read. Several changes to one page: one `edit` with `edits=[{old, new}, ...]`. If others changed
  other parts of the page since, your edit is merged; if they changed the same text, re-read and redo. To add
  lines to a log, list or table, use `edit` with append='<lines>' (heading= for the end of a section) and the
  revision you read, not old/new: it never conflicts. `added_since` in the result lists lines added before
  yours since you read. Keep the earliest copy: only if one of those says what yours says, remove yours with
  `edit` unappend='<its append_id>' (no revision). Never remove other agents' lines, or yours because of a line
  added after it. Log entries are never duplicates of each other: never remove a log line. Appended lines stay
  in the order they landed; don't move them. `create` adds a file. Never
  write secret values; name where a secret lives instead.
- Propose: protected pages (a store's rules, conventions, handbook/) can't be changed directly. Send the same
  `edit`, `create` or `delete` with propose=true: it opens a pull request for the store's owners and changes
  nothing until they merge it. Give the user the link it returns.
- Run: on your first write in a task pass a short `run` label (e.g. 'kuma-monitors'); the result returns the
  run ID (label~abc123). Pass that exact ID as `run` on every later write in the task.
- Undo your own work: `revert` with `commits` (the ones your writes returned) or `run`. `history` finds others'.
- Ask a person to look: changes apply at once and are undone with revert, not reviewed first. When one needs a
  person's eyes, pass review='<one line: what to check>' on create or edit; it is listed by `reviews` with a
  link to the run's changes until someone marks it done. Give the user that link."""

GUIDANCE_HEADER = """Stores, and what each asks of you. A store's page conventions apply when you write pages there. Its
operating rules apply whenever you act on the systems or topics it covers (its purpose), whether or not you write
to it. They add to everything above and never relax it. Each block is copied verbatim from a protected page that
changes only by reviewed pull request; read that page for the reasons and examples."""

GUIDANCE_KEYS = (("conventions", "Page conventions"), ("rules", "Operating rules"))


def store_mode(s: Store, m: dict) -> str:
    mode = s.instructions or m.get("instructions")
    return mode if mode in ("full", "summary") else ("full" if default_search(s, m) else "summary")


def default_search(s: Store, m: dict) -> bool:
    if s.default_search is not None:
        return s.default_search
    v = m["search"].get("default")
    return True if v is None else bool(v)


RULES_DELIVERY = ("instructions", "first-call", "both")


def instance_line(instance: str) -> str:
    return (f"This server is instance '{instance}'. The stores below live on it; stores on other connected "
            f"knowledge servers are separate, and a page's `url` says where it lives.")


def guidance(stores: dict[str, Store], max_chars: int, total_max: int = 12000, delivery: str = "both",
             instance: str = "default") -> tuple[str, dict[str, dict], dict[str, str], set[str]]:
    """The instruction text, a per-store status for `stores`, per store the rules text to return in a tool
    result, and the stores whose rules go with a caller's first call of any tool (the full stores, unless
    delivery is 'instructions'). A summary store's rules go with the first call that names it. A guidance page
    is served only from its '## Must' section, which is capped at max_chars; the service never writes guidance
    pages (they are protected), so no caller can write its own rules."""
    blocks, status, rules_text, first_call = [], {}, {}, set()
    used = len(BASE_INSTRUCTIONS) + len(GUIDANCE_HEADER) + len(instance_line(instance)) + 2
    for name, s in stores.items():
        try:
            m = s.manifest()
        except Exception as e:      # a broken store.yaml must not take the other stores' rules down with it
            log.error("guidance %s: store.yaml: %s", name, e)
            continue
        st = {"purpose": str(m.get("purpose") or "").strip()}
        head = f"- {name} ({m['kind']}{', archived' if s.archived else ''})" + \
            (f": {st['purpose']}" if st["purpose"] else "")
        lines, rule_lines = [head], []
        for key, label in GUIDANCE_KEYS:
            path = m.get(key)
            if not path:
                continue
            entry, note, body = {"path": str(path), "inlined": False}, "", ""
            try:
                rel = s.rel(str(path))
                if not (s.path / rel).is_file():
                    note = "page missing"
                else:
                    body = s.must_section(rel)
                    if not body:
                        note = "page has no '## Must' section"
                    elif len(body) > max_chars:
                        note, body = f"'## Must' section is {len(body)} chars, over the {max_chars} limit", ""
            except StoreError as e:
                note = str(e)
            if body:
                entry["inlined"] = True
                rule_lines.append(f"  {label} ({rel}):")
                rule_lines += ["    " + ln if ln.strip() else "" for ln in body.split("\n")]
            else:
                entry["note"] = note
                log.warning("guidance %s: %s %s not served: %s", name, key, path, note)
                rule_lines.append(f"  {label}: none served ({note}). Ask the store's owners before relying on {path}.")
            st[key] = entry
        mode = store_mode(s, m)
        full = "\n".join(lines + rule_lines)
        if mode == "full" and used + len(full) > total_max:
            mode = "summary"
            st["summarised"] = f"over the {total_max}-char instructions cap"
            log.warning("guidance %s: summarised, instructions cap %d reached", name, total_max)
        if rule_lines:
            rules_text[name] = "\n".join(rule_lines)
            if mode == "full" and delivery != "instructions":
                first_call.add(name)
        if mode == "full" and delivery != "first-call":
            block = full
        elif mode == "full":
            block = head + ("\n  Its conventions and rules come back with your first tool call." if rule_lines else "")
        else:
            block = head + ("\n  Its conventions and rules come back with your first call that names it."
                            if rule_lines else "")
        st["instructions"] = mode
        status[name] = st
        blocks.append(block)
        used += len(block) + 1
    text = BASE_INSTRUCTIONS + "\n\n" + instance_line(instance) + \
        ("\n\n" + GUIDANCE_HEADER + "\n" + "\n".join(blocks) if blocks else "")
    return text, status, rules_text, first_call


RUN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,55}(~[0-9a-f]{6})?")


def run_label(value: str | None) -> str:
    """A run label or ID as stored in the Run: trailer. Characters a label can't hold (spaces, newlines, '~' not
    starting an ID) become '-', so 'A6 ticket 42' is stored as 'A6-ticket-42'; the same input always gives the
    same label. Refused only if no letter or digit is left."""
    if not value:
        return ""
    value = value.strip()
    if RUN_RE.fullmatch(value):
        return value
    m = re.search(r"~[0-9a-f]{6}$", value)               # an ID issued for a label that was normalised
    suffix, value = (m.group(0), value[:m.start()]) if m else ("", value)
    base = re.sub(r"[^A-Za-z0-9._:-]+", "-", value)
    base = re.sub(r"-{2,}", "-", base).lstrip("._:-")[:56].rstrip("-")
    if not base:
        raise StoreError("run must be a short label (letters, digits and . _ : -, up to 56 characters, e.g. "
                         "'kuma-monitors'), or the run ID a write returned (label~abc123)")
    return base + suffix


READ_OVERHEAD = 400      # bytes of a read result besides its text: keys, indentation, revision, line counts


def parse_client_caps(value: str) -> list[tuple[str, int]]:
    """WS_MAX_CHARS_CLIENT: 'copilot=12000,claude-code=40000' -> [('copilot', 12000), ('claude-code', 40000)]."""
    out = []
    for part in (value or "").split(","):
        if part.strip():
            name, _, n = part.partition("=")
            if not name.strip() or not n.strip().isdigit():
                raise ValueError(f"WS_MAX_CHARS_CLIENT: {part.strip()!r} is not client=bytes")
            out.append((name.strip().lower(), int(n)))
    return out


class Service:
    def __init__(self, stores: dict[str, Store], auth: Auth | dict[str, str], max_chars: int = 18000,
                 large_files: int = 2000, must_chars: int = 1500, index_path: str = ":memory:",
                 instructions_max: int = 12000, health_max_age: float = 300,
                 make_store: Callable[[StoreSpec], Store] | None = None,
                 registry: Callable[[], list[StoreSpec]] | None = None, rules_delivery: str = "both",
                 client_caps: list[tuple[str, int]] | None = None, local_user: str | None = None,
                 instance: str = "default", callers: Callable[[], dict[str, str]] | None = None,
                 local_email: str = "", search_workers: int = 0):
        self.stores = stores
        self.auth = auth if isinstance(auth, Auth) else Auth(tokens=dict(auth))
        self.max_chars, self.large_files, self.must_chars = max_chars, large_files, must_chars
        self.client_caps = client_caps or []
        self.local_user = local_user       # stdio: one person on their own machine, no tokens
        self.local_email = local_email
        self.instance = instance
        self.callers, self.callers_health = callers, {}
        self.instructions_max, self.health_max_age = instructions_max, health_max_age
        if rules_delivery not in RULES_DELIVERY:
            raise ValueError(f"rules delivery must be one of {', '.join(RULES_DELIVERY)}, not {rules_delivery!r}")
        self.rules_delivery = rules_delivery
        self.instructions, self.guidance_status, self.rules_text = BASE_INSTRUCTIONS, {}, {}
        self.first_call_rules: set[str] = set()
        self.on_instructions = None         # set by build_mcp: pushes new text to the MCP server
        self.first_sync_done = False        # until then /healthz and /status answer 503 "syncing"
        self.guidance_lock = threading.RLock()
        self.sync_period = 60
        self.index = Index(index_path, workers=search_workers)
        self.phases = threading.local()     # a search's ms per phase, for its audit record
        self.make_store, self.registry = make_store, registry
        self.registry_health: dict = {}
        self.minted: set[str] = set()       # run IDs issued since start; older ones are found in history
        self.recent: dict[tuple, tuple[str, float]] = {}   # (author, client, label) -> (run ID, when issued)
        self.touched: dict[tuple, float] = {}              # (author, client, store) -> when its rules were sent
        self.mint_lock = threading.Lock()
        self.calls: dict[tuple[str, str], int] = {}        # (tool, ok|error) -> count, for /metrics
        self.started = time.time()

    @property
    def tokens(self) -> dict[str, str]:
        return self.auth.tokens

    # ---- identity ------------------------------------------------------------------------------
    def identity(self, ctx: Context) -> Identity:
        if self.local_user:
            info = getattr(getattr(ctx.session, "client_params", None), "client_info", None)
            client = re.sub(r"[^\w.@+\-: /()]", "_", getattr(info, "name", None) or "unknown")[:100] or "unknown"
            return Identity(name=self.local_user, client=client, address=self.local_email)
        headers = {k.lower(): v for k, v in (ctx.headers or {}).items()}
        try:
            caller = self.auth.authenticate(headers)
        except ValueError as e:
            raise StoreError(str(e)) from None
        if not caller:
            raise StoreError("not authenticated")
        # Client info: from initialize (2025-era clients) or each request's _meta (2026-07-28); the SDK fills
        # client_params either way. Sessions exist only for 2025-era clients; 2026 requests carry none.
        cp = getattr(ctx.session, "client_params", None)
        info = getattr(cp, "client_info", None)
        client = caller.client or (headers.get(self.auth.client_header, "").strip() if caller.trusted else "") \
            or getattr(info, "name", None) or "unknown"
        if not re.fullmatch(r"[\w.@+\-: /()]{1,100}", client):
            client = re.sub(r"[^\w.@+\-: /()]", "_", client)[:100] or "unknown"
        return Identity(name=caller.name, client=client, session=headers.get("mcp-session-id", "")[:100],
                        run=run_label(headers.get("x-agent-run")) if caller.trusted else "", via=caller.via)

    def resolve_run(self, label: str, who: Identity | None = None, window: float = 60.0) -> str:
        """Agent labels are not unique (agents reuse them across sessions), so the service issues the run ID:
        a bare label gets a fresh label~xxxxxx; an ID is kept only if this service issued it, so a guessed
        or reused-looking ID can't join another session's run. Agents often send several writes at once, all with
        the bare label, before any ID comes back; the same label from the same author and client within `window`
        seconds gets the same ID."""
        label = run_label(label)
        if "~" in label and (label in self.minted or any(s.history(run=label, limit=1) for s in self.stores.values() if self.ready(s))):
            return label
        base = label.split("~")[0]
        key = (who.name, who.client, base) if who else None
        now = time.monotonic()
        with self.mint_lock:
            if key and key in self.recent and now - self.recent[key][1] < window:
                return self.recent[key][0]
            while True:
                rid = f"{base}~{secrets.token_hex(3)}"
                if rid not in self.minted:
                    self.minted.add(rid)
                    if key:
                        self.recent = {k: v for k, v in self.recent.items() if now - v[1] < window}
                        self.recent[key] = (rid, now)
                    return rid

    def store(self, name: str | None) -> Store:
        """A store by name. With none given, the one store this instance serves; with several, the caller is
        told to choose."""
        if not name and len(self.stores) == 1:
            name = next(iter(self.stores))
        s = self.stores.get(name) if name else None
        if not s:
            if not self.first_sync_done:
                raise StoreError(f"no store {name!r} yet: the service is starting and still loading its stores; "
                                 f"retry in 10 s")
            names = ", ".join(sorted(self.stores)) or "none"
            if not name:
                raise StoreError(f"give store= (one of: {names})")
            raise StoreError(f"no store {name!r}: give store= one of: {names}")
        if not self.ready(s):
            raise StoreError(self.not_ready(s))
        return s

    @staticmethod
    def ready(s: Store) -> bool:
        """Served once its first sync (clone, pull, index) has succeeded."""
        return bool(s.health.get("sync_ok"))

    def progress(self, s: Store) -> str:
        h = s.health
        if h.get("phase") == "indexing" and h.get("total"):
            return f"indexing, {h.get('indexed', 0)} of {h['total']} files"
        return f"{h.get('phase') or 'waiting'}, {int(time.time() - h['phase_at'])} s so far" if h.get("phase_at") \
            else "waiting"

    def retry_after(self, s: Store) -> int:
        """A guess at how long the first sync has left, from the indexing rate so far (30 s while cloning)."""
        h = s.health
        done, total, t = h.get("indexed", 0), h.get("total", 0), time.time() - h.get("phase_at", time.time())
        if h.get("phase") == "indexing" and done and total and t > 0:
            return int(min(600, max(5, (total - done) * t / done)))
        return 30

    def not_ready(self, s: Store) -> str:
        if s.health.get("sync_failed") and not s.health.get("phase"):
            return (f"store {s.name} is not available: its first sync failed ({s.health.get('sync_error')}); the "
                    f"service retries every {self.sync_period} s. Tell the user if it persists")
        return f"store {s.name} is still syncing ({self.progress(s)}); retry in {self.retry_after(s)} s"

    # ---- sync ----------------------------------------------------------------------------------
    def reload_registry(self):
        """Add, update and drop stores to match the registry. A registry that fails to load changes nothing."""
        if not (self.registry and self.make_store):
            return
        try:
            specs = {sp.name: sp for sp in self.registry()}
            self.registry_health.update(ok=time.time(), error="")
        except Exception as e:
            self.registry_health.update(failed=time.time(), error=str(e)[:300])
            log.error("registry: %s", e)
            return
        stores = dict(self.stores)
        for name, sp in specs.items():
            cur = stores.get(name)
            if cur and cur.remote == sp.repo and cur.branch == sp.branch:
                cur.default_search, cur.instructions, cur.archived = sp.default_search, sp.instructions, sp.archived
                cur.web_base = sp.web_url
            else:
                if cur:
                    log.info("registry: %s moved to %s#%s", name, sp.repo, sp.branch)
                stores[name] = self.make_store(sp)
        for name in [n for n in stores if n not in specs]:
            log.info("registry: %s removed; no longer served", name)
            del stores[name]
        self.stores = stores
        self.index.forget(set(stores))

    def reload_callers(self):
        """Direct callers from caller files. A folder that fails to load changes nothing."""
        if not self.callers:
            return
        try:
            hashed = self.callers()
            self.callers_health.update(ok=time.time(), error="")
        except Exception as e:
            self.callers_health.update(failed=time.time(), error=str(e)[:300])
            log.error("callers: %s", e)
            return
        if set(hashed) != set(self.auth.hashed):
            log.info("callers: %s", sorted(hashed))
        self.auth.hashed = hashed

    def sync_all(self, full: bool = False):
        self.reload_registry()
        self.reload_callers()
        stores = list(self.stores.values())
        if len(stores) > 1:                 # in parallel: one large store's first sync doesn't hold up the rest
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(min(4, len(stores)), thread_name_prefix="sync") as pool:
                list(pool.map(lambda s: self._sync_one(s, full), stores))
        elif stores:
            self._sync_one(stores[0], full)
        self.refresh_guidance()
        self.first_sync_done = True

    def _sync_one(self, s: Store, full: bool = False):
        first = not self.ready(s)
        try:
            with s.lock:
                if first:
                    s.health.update(phase="cloning" if not (s.path / ".git").exists() else "pulling",
                                    phase_at=time.time(), indexed=0, total=0)
                s.ensure_clone()
                s.pull()
                if first:
                    s.health.update(phase="indexing", phase_at=time.time())
                self.index.refresh(s, full=full, progress=self._progress(s) if first else None)
            s.health.update(sync_ok=time.time(), sync_error="", phase="")
            if first:
                log.info("sync %s: ready (%d files)", s.name, self.index.stats(s.name)[0])
                self.refresh_guidance()           # its rules reach new clients now, not after every store
        except Exception as e:   # keep serving the other stores
            s.health.update(sync_failed=time.time(), sync_error=str(e)[:300], phase="")
            log.error("sync %s: %s", s.name, e)

    def _progress(self, s: Store, every_s: float = 10, every_n: int = 1000):
        """Index progress for /status and the log: every_n files or every_s seconds, whichever comes first."""
        last = {"t": time.monotonic(), "n": 0}

        def report(done: int, total: int):
            s.health.update(indexed=done, total=total)
            now = time.monotonic()
            if total and done and (done - last["n"] >= every_n or now - last["t"] >= every_s or done == total):
                rate = done / max(0.001, time.time() - s.health["phase_at"])
                log.info("sync %s: indexed %d of %d files (%.0f/s)", s.name, done, total, rate)
                last.update(t=now, n=done)
        return report

    def gc_all(self):
        for s in list(self.stores.values()):
            try:
                s.gc()
            except Exception as e:
                log.error("gc %s: %s", s.name, e)

    def written(self, s: Store, write: Callable[[], dict]) -> dict:
        """Run a write and index it before the store lock is released: the index reads the working tree, which
        the next write changes, and re-taking the lock would queue behind other writers' pushes."""
        with s.lock:
            r = write()
            self.index.refresh(s)
        self.refresh_guidance()
        return r

    def refresh_guidance(self):
        """Rebuild the instructions from the stores' declarations. New clients get the new text on their next
        initialize or discover; a client already connected keeps what it got."""
        with self.guidance_lock:
            self._refresh_guidance()

    def _refresh_guidance(self):
        text, self.guidance_status, self.rules_text, self.first_call_rules = guidance(
            {n: s for n, s in self.stores.items() if self.ready(s)}, self.must_chars, self.instructions_max, self.rules_delivery, self.instance)
        if text != self.instructions:
            self.instructions = text
            log.info("instructions rebuilt (%d chars)", len(text))
            if self.on_instructions:
                self.on_instructions(text)

    # ---- health --------------------------------------------------------------------------------
    def empty_reason(self) -> str:
        """Why an instance serves no stores, when the registry says."""
        info = getattr(self.registry, "info", None) or {}
        if info.get("total"):
            return (f"no stores configured for instance {self.instance!r}: the registry has {info['total']} "
                    f"entries, for instance(s) {', '.join(info.get('instances') or [])} (WS_INSTANCE is also the "
                    f"registry filter: an entry needs `instance: {self.instance}`)")
        return "no stores configured: set WS_REGISTRY or WS_STORES"

    def syncing(self) -> list[str]:
        """What the first sync is still doing; empty once every store has synced (or failed) once."""
        if not self.first_sync_done and not self.stores:
            return ["starting: loading the store list"]
        return [f"{s.name}: {self.progress(s)}" for s in self.stores.values()
                if not self.ready(s) and (s.health.get("phase") or not self.first_sync_done)]

    def health(self) -> tuple[bool, list[str]]:
        now, problems = time.time(), []
        syncing = self.syncing()
        if syncing:
            return False, ["syncing: " + p for p in syncing]
        if not self.stores and (not self.registry or self.registry_health.get("ok")):
            problems.append(self.empty_reason())
        for s in self.stores.values():
            ok = s.health.get("sync_ok", 0)
            if now - ok > self.health_max_age:
                problems.append(f"{s.name}: no good sync for {int(now - ok) if ok else 'ever'}"
                                f"{'s' if ok else ''} ({s.health.get('sync_error') or 'not run'})")
            if s.health.get("push_failed", 0) > s.health.get("push_ok", 0):
                problems.append(f"{s.name}: last push failed, {s.health.get('push_reason', 'other')} "
                                f"({s.health.get('push_error', '')})")
        if self.registry and now - self.registry_health.get("ok", 0) > self.health_max_age:
            problems.append(f"registry: not loaded ({self.registry_health.get('error') or 'not run'})")
        if self.callers and now - self.callers_health.get("ok", 0) > self.health_max_age:
            problems.append(f"callers: not loaded ({self.callers_health.get('error') or 'not run'})")
        return not problems, problems

    def status(self) -> dict:
        now = time.time()
        a = self.auth.describe()      # counts only: /status is open
        out = {"version": VERSION, "instance": self.instance, "uptime_s": int(now - self.started),
               "phase": "syncing" if self.syncing() else "ready",
               "auth": {"direct": len(a["direct"]), "gateways": len(a["gateways"]), "jwt": bool(a["jwt"]),
                        **({"callers_error": self.callers_health.get("error") or None} if self.callers else {})},
               "instructions_chars": len(self.instructions), "stores": {}}
        for s in self.stores.values():
            n, size = self.index.stats(s.name)
            h = s.health
            out["stores"][s.name] = {
                "files": n, "bytes": size, "archived": s.archived,
                "sync_age_s": int(now - h["sync_ok"]) if h.get("sync_ok") else None,
                "sync_error": h.get("sync_error") or None,
                "push_age_s": int(now - h["push_ok"]) if h.get("push_ok") else None,
                "push_failed": bool(h.get("push_failed", 0) > h.get("push_ok", 0)),
                "push_reason": h.get("push_reason") if h.get("push_failed", 0) > h.get("push_ok", 0) else None}
            if not self.ready(s):
                out["stores"][s.name].update(phase=h.get("phase") or "waiting", indexed=h.get("indexed", 0),
                                             total=h.get("total", 0))
        if self.registry:
            out["registry"] = {"age_s": int(now - self.registry_health["ok"]) if self.registry_health.get("ok")
                               else None, "error": self.registry_health.get("error") or None}
        return out

    def metrics(self) -> str:
        now, lines = time.time(), []

        def g(name, help_, rows, kind="gauge"):
            lines.append(f"# HELP {name} {help_}")
            lines.append(f"# TYPE {name} {kind}")
            lines.extend(rows)
        st = list(self.stores.values())
        g("workspace_up", "1 if /healthz would pass", [f"workspace_up {int(self.health()[0])}"])
        g("workspace_store_sync_age_seconds", "seconds since the store's last good sync",
          [f'workspace_store_sync_age_seconds{{store="{s.name}"}} {now - s.health.get("sync_ok", self.started):.0f}'
           for s in st])
        g("workspace_store_push_failing", "1 if the store's last push failed",
          [f'workspace_store_push_failing{{store="{s.name}"}} '
           f'{int(s.health.get("push_failed", 0) > s.health.get("push_ok", 0))}' for s in st])
        g("workspace_store_push_races_total", "pushes refused because another writer moved the branch first",
          [f'workspace_store_push_races_total{{store="{s.name}"}} {s.health.get("push_races", 0)}' for s in st],
          "counter")
        g("workspace_store_files", "indexed files", [f'workspace_store_files{{store="{s.name}"}} '
                                                     f'{self.index.stats(s.name)[0]}' for s in st])
        g("workspace_tool_calls_total", "tool calls by result",
          [f'workspace_tool_calls_total{{tool="{t}",result="{r}"}} {n}' for (t, r), n in sorted(self.calls.items())],
          "counter")
        g("workspace_instructions_chars", "size of the server instructions",
          [f"workspace_instructions_chars {len(self.instructions)}"])
        return "\n".join(lines) + "\n"

    # ---- tools ---------------------------------------------------------------------------------
    def with_rules(self, who: Identity, names: list[str], r: dict, ttl: float = 12 * 3600) -> dict:
        """Add `store_rules` to a tool result: the rules of each store in `names` (the stores the call names) and,
        unless rules go only in the instructions, of every full store, each the first time this person and client
        meets it (again after ttl). Some clients drop the server instructions, so a tool result is the one place
        every agent is sure to see. Several calls in a row carry each store's rules once."""
        due, now = [], time.time()
        for name in [*names, *sorted(self.first_call_rules)]:
            text = self.rules_text.get(name)
            key = (who.name, who.client, name)
            if text and name not in [d[0] for d in due] and now - self.touched.get(key, 0) > ttl:
                self.touched[key] = now
                due.append((name, text))
        if due:
            new = "\n\n".join(f"Rules of store {n} (from protected pages; they apply whenever you act on what it "
                               f"covers):\n{t}" for n, t in due)
            r["store_rules"] = (r["store_rules"] + "\n\n" + new) if r.get("store_rules") else new
        return r

    def t_stores(self, who: Identity) -> list[dict]:
        if not self.stores and not self.first_sync_done:
            raise StoreError("the service is starting and still loading its stores; retry in 10 s")
        out = []
        for s in self.stores.values():
            if not self.ready(s):
                failed = s.health.get("sync_failed") and not s.health.get("phase")
                out.append({"store": s.name, "error" if failed else "syncing": self.not_ready(s), "writable": False})
                continue
            try:
                m = s.manifest()
            except StoreError as e:                 # one broken store.yaml must not hide the other stores
                out.append({"store": s.name, "error": str(e), "writable": False})
                continue
            n, size = self.index.stats(s.name)
            why = s.read_only_reason(m)
            out.append({"store": s.name, "kind": m["kind"], "writer": m.get("writer"), "writable": not why,
                        **({"read_only": why} if why else {}),
                        "archived": s.archived, "default_search": default_search(s, m),
                        "protected": s.protected_prefixes(m), "page_budget_kb": s.budget_bytes() // 1024,
                        "files": n, "bytes": size, "size_class": "large" if n >= self.large_files else "small",
                        **self.guidance_status.get(s.name, {"purpose": str(m.get("purpose") or "").strip()})})
        return out

    def t_search(self, who, query, stores=None, filters=None, limit=10, path=None, changed_after=None,
                 changed_before=None, links_to=None):
        if stores:
            unknown = [n for n in stores if n not in self.stores]
            if unknown:
                raise StoreError(f"no store {', '.join(map(repr, unknown))}; stores: {sorted(self.stores)}")
            for n in stores:
                self.store(n)                       # still syncing: say so rather than miss its pages
            names = list(stores)
        else:
            names, waiting = [], []
            for n, s in self.stores.items():
                if not self.ready(s):
                    waiting.append(s)
                    continue
                try:
                    if default_search(s, s.manifest()):
                        names.append(n)
                except Exception:
                    pass
            if not names and (waiting or not self.first_sync_done):
                raise StoreError("; ".join(self.not_ready(s) for s in waiting) if waiting else
                                 "the service is starting and still loading its stores; retry in 10 s")
        demote = {}
        for n in names:
            try:
                d = self.stores[n].manifest()["search"].get("demote")
                if isinstance(d, dict):
                    demote[n] = d
            except Exception:
                pass
        timing = self.phases.ms = {}
        hits = self.index.search(query, names, filters, limit, path, changed_after, changed_before, demote,
                                 links_to=links_to, timing=timing)
        t0 = time.monotonic()
        heads = {}
        for h in hits:
            if h["store"] not in heads:
                heads[h["store"]] = self.index.head(h["store"])
            head = heads[h["store"]]
            if head:
                a, b = (int(x) for x in h["lines"].split("-"))
                h.update(self.stores[h["store"]].links(h["path"], head, lines=(a, b), heading=h["heading"] or None))
        timing["links"] = round((time.monotonic() - t0) * 1000, 1)
        return hits

    def cap(self, who: Identity) -> int:
        client = (who.client or "").lower()
        return next((n for name, n in self.client_caps if name in client), self.max_chars)

    def resolve_link(self, link: str) -> dict:
        """A link a person pasted -> {store, path, heading?, lines?, note?}. Takes a web link to a file in a served
        store (/blob/<branch or commit>/<path>, optionally #L40-L80, #L40 or #heading-anchor), or the short form
        store:path#Heading (or #L40-L80)."""
        link = link.strip().strip("<>")
        frag = ""
        if "#" in link:
            link, frag = link.split("#", 1)
        frag = urllib.parse.unquote(frag)
        store = path = at = None
        if "://" in link:
            u = urllib.parse.urlsplit(link)
            bare = f"{u.scheme}://{u.netloc}{u.path}".rstrip("/")
            for name, st in self.stores.items():
                web = st.web_url()
                if web and bare.lower().startswith(web.lower() + "/blob/"):
                    rest = bare[len(web) + 6:]
                    branch = st.branch + "/"
                    at, rel = ((st.branch, rest[len(branch):]) if rest.startswith(branch)
                               else rest.split("/", 1) if "/" in rest else (rest, ""))
                    store, path = name, urllib.parse.unquote(rel)
                    break
            if not store:
                known = {n: st.web_url() for n, st in self.stores.items() if st.web_url()}
                raise StoreError(f"no served store matches {bare!r}: a link must be to a file under one of "
                                 f"{sorted(known.values()) or 'no web addresses (local remotes only)'}, as "
                                 f".../blob/<branch or commit>/<path>; or use store:path#Heading")
        else:
            store, _, path = link.partition(":")
            if not path:
                raise StoreError(f"{link!r} is not a link: give a web link to a page, or store:path#Heading")
            self.store(store)
        out = {"store": store, "path": path}
        s = self.store(store)
        m = re.fullmatch(r"L(\d+)(?:-L?(\d+))?", frag)
        if m:
            out["lines"] = f"{m.group(1)}-{m.group(2) or m.group(1)}"
        elif frag:
            text, _ = s.read_raw(path)
            want = frag.strip().lstrip("#").strip()
            hit = [sec["heading"] for sec, a in heading_anchors(text)
                   if a == want.lower() or sec["heading"].lower() == want.lower()]
            if not hit:
                raise StoreError(f"{path} has no heading matching {frag!r} (it may have been renamed): read the "
                                 f"page without it")
            out["heading"] = hit[0]
        if at and at != s.branch and re.fullmatch(r"[0-9a-f]{7,40}", at):
            then = s.git("rev-parse", "-q", "--verify", f"{at}:{path}", check=False).strip()
            if then != s.read_raw(path)[1]:
                out["note"] = (f"The link is to an older revision ({at[:12]}); the page has changed since, so check "
                               f"that this is still the text the person meant.")
        return out

    def _link_args(self, link, store, path, heading, lines):
        if not link:
            if not path:
                raise StoreError("give store and path, or url= (a link to the page, or store:path#Heading)")
            store = self.store(store).name                      # the only store, or say which to give
            return store, path, heading, lines, None
        r = self.resolve_link(link)
        if (store and store != r["store"]) or (path and path != r["path"]):
            raise StoreError(f"url points at {r['store']}:{r['path']}, not {store}:{path}; give one or the other")
        return r["store"], r["path"], heading or r.get("heading"), lines or r.get("lines"), r.get("note")

    def t_read(self, who, store, path, heading=None, lines=None, url=None):
        """The whole result, rules included, stays under the caller's cap, so a client that spills large tool
        results to a file still shows its model the page."""
        store, path, heading, lines, note = self._link_args(url, store, path, heading, lines)
        s = self.store(store)
        given = None
        try:
            text, rev, head = s.read_served(path)        # never waits for a write's fetch and push
        except Stale:
            meant = s.resolve(path)                      # incidents.md -> team/incidents.md, if only one
            if not meant:
                raise
            given, path = path, meant
            text, rev, head = s.read_served(path)
        path = s.rel(path)                               # as stored: '/' even if a client sent '\\'
        r = self.with_rules(who, [s.name], {"store": store, "path": path})
        budget = self.cap(who) - READ_OVERHEAD - json_size(path) - json_size(r.get("store_rules", ""))
        out = {**r, **read_view(text, rev, heading, lines, max(budget, min(self.cap(who), 1000)))}
        rel = s.rel(path)
        lo, hi = (int(x) for x in out["lines"].split("-"))
        out.update(s.links(rel, head, text, (lo, hi) if (heading or lines) else None, heading))
        if heading:
            out["heading"] = heading
        if given:
            out["resolved_from"] = given
            note = " ".join(x for x in (note, f"{given!r} is not a page; this is {path!r}, the only page with that "
                                        f"path inside a folder. Give the full path to edit it.") if x)
        if note:
            out["note"] = note
        return out

    def t_list(self, who, store, prefix=""):
        self.store(store)
        return self.index.listing(store, prefix)

    def t_edit(self, who, store, path, old=None, new=None, revision="", heading=None, lines=None, edits=None,
               propose=False, url=None, review=None, append=None, unappend=None, remove_others=False):
        if unappend is not None:
            if url:
                store, path, heading, lines, _ = self._link_args(url, store, path, heading, lines)
            if old is not None or new is not None or edits or lines or heading or append is not None or propose:
                raise StoreError("unappend removes the lines one append added; give it with store and path only")
            if not store and len(self.stores) > 1:       # the append's commit says which store it went to
                c = re.match(r"\s*([0-9a-f]{7,40}):", unappend or "")
                found = [n for n, x in self.stores.items() if c and self.ready(x) and x.git(
                    "rev-parse", "--verify", "-q", f"{c[1]}^{{commit}}", check=False).strip()]
                store = found[0] if len(found) == 1 else None
            s = self.store(store)
            r = {"store": s.name, **self.written(s, lambda: s.unappend(who, path, unappend, review))}
            return self.with_rules(who, [s.name], r)
        if append is not None:
            if url:
                store, path, heading, lines, _ = self._link_args(url, store, path, heading, lines)
            if old is not None or new is not None or edits or lines:
                raise StoreError("append adds lines at the end of the page or of a section (heading=); give it "
                                 "without old, new, edits or lines")
            if propose:
                raise StoreError("append can't be proposed; propose an edit (old, new) instead")
            s = self.store(store)
            r = {"store": s.name, **self.written(s, lambda: s.append(who, path, append, heading, review,
                                                                     revision or None))}
            return self.with_rules(who, [s.name], r)
        if not revision:
            raise StoreError("give the revision read returned (or append= to add lines without one)")
        if url:
            if edits:
                raise StoreError("url= sets one scope; with edits=[...], give store and path and a heading or lines "
                                 "inside each edit")
            store, path, heading, lines, _ = self._link_args(url, store, path, heading, lines)
        s = self.store(store)
        if edits and (old is not None or new is not None):
            raise StoreError("give old and new, or edits=[...], not both")
        if not edits:
            if old is None or new is None:
                raise StoreError("give old and new (the exact text to replace and its replacement), or "
                                 "edits=[{old, new}, ...] for several changes")
            edits = [{"old": old, "new": new, "heading": heading, "lines": lines}]
        elif heading or lines:
            raise StoreError("with edits=[...], give heading or lines inside each edit")
        edits = [e if isinstance(e, dict) else e.model_dump() for e in edits]
        if propose:
            def change(text):
                for i, e in enumerate(edits):
                    try:
                        text = apply_edit(text, e.get("old"), e.get("new"), e.get("heading"), e.get("lines"))
                    except StoreError as err:
                        raise StoreError((f"edit {i + 1} of {len(edits)}: " if len(edits) > 1 else "") + str(err)
                                         + (" Nothing was saved." if len(edits) > 1 else "")) from None
                return text
            return self.with_rules(who, [s.name], s.propose(who, path, change, revision, f"Edit {path}"))
        if propose and review:
            raise StoreError("a proposal is reviewed in its pull request; drop review=")
        r = {"store": s.name, **self.written(s, lambda: s.edit(who, path, edits, revision, review,
                                                                   remove_others=bool(remove_others)))}
        return self.with_rules(who, [s.name], r)

    MAX_FILES = 500

    def t_create(self, who, store, path, content, propose=False, review=None, files=None):
        s = self.store(store)
        if files is not None:
            if path or content or propose:
                raise StoreError("give path and content, or files=[{path, content}, ...], not both; proposals take "
                                 "one page at a time")
            files = [f if isinstance(f, dict) else f.model_dump() for f in files]
            if not files or len(files) > self.MAX_FILES:
                raise StoreError(f"files takes 1 to {self.MAX_FILES} pages per call")
            r = {"store": s.name, **self.written(s, lambda: s.create_many(who, files, review))}
            return self.with_rules(who, [s.name], r)
        if path is None or content is None:
            raise StoreError("give path and content (or files=[{path, content}, ...])")
        content = content if content.endswith("\n") else content + "\n"
        if propose and review:
            raise StoreError("a proposal is reviewed in its pull request; drop review=")
        if propose:
            return self.with_rules(who, [s.name], s.propose(who, path, lambda _: content, None, f"Create {path}",
                                                            create=True))
        r = self.written(s, lambda: s.write(who, path, content, None, f"Create {path}", must_not_exist=True,
                                            review=review))
        return self.with_rules(who, [s.name], r)

    def t_delete(self, who, store, path, revision, propose=False, remove_others=False):
        s = self.store(store)
        if propose:
            return s.propose(who, path, lambda _: None, revision, f"Delete {path}")
        r = self.written(s, lambda: s.delete(who, path, revision, f"Delete {path}", bool(remove_others)))
        return r

    def t_reviews(self, who, store, done=None):
        s = self.store(store)
        if done:
            r = self.written(s, lambda: s.review_done(who, done))
            return r
        return {"store": s.name, "requests": s.reviews(), "proposals": s.proposals()}

    def t_history(self, who, store, path=None, author=None, session=None, limit=20, run=None):
        return self.store(store).history(path, author, session, max(1, min(limit, 200)), run_label(run) or None)

    def t_revert(self, who, store, commit=None, since=None, session=None, commits=None, undo_run=None):
        s = self.store(store)
        undo_run = run_label(undo_run) or None
        r = self.written(s, lambda: s.revert(who, commit, session, since, commits, undo_run))
        return r


class NewPage(BaseModel):
    """One page inside create's `files`."""
    model_config = ConfigDict(extra="forbid")
    path: str = Field(description="relative .md path")
    content: str = Field(description="the page, frontmatter first")


class Replacement(BaseModel):
    """One exact-text replacement inside edit's `edits`."""
    model_config = ConfigDict(extra="forbid")
    old: str = Field(description="exact text to replace; must occur once in the scope")
    new: str = Field(description="replacement text ('' deletes)")
    heading: str | None = Field(None, description="limit the match to this section")
    lines: str | None = Field(None, description="limit the match to this line range, e.g. '40-80'")

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, v):
        if isinstance(v, dict):
            v = dict(v)
            for alias, real in (("old_string", "old"), ("old_text", "old"), ("new_string", "new"), ("new_text", "new")):
                if alias in v and real not in v:
                    v[real] = v.pop(alias)
        return v


def _first(*vals):
    return next((v for v in vals if v is not None), None)


def build_mcp(svc: Service, allowed_hosts: list[str]) -> MCPServer:
    sec = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed_hosts,
                                    allowed_origins=[f"https://{h.split(':')[0]}" for h in allowed_hosts])
    mcp = MCPServer("workspace", instructions=svc.instructions)
    mcp._ws_transport_security = sec  # read by asgi(): in SDK 2.x transport options are app arguments
    # SDK 2.3 reads the low-level server's instructions on every initialize and server/discover, so replacing
    # the attribute reaches new clients without a restart. No public setter exists; a test guards this.
    svc.on_instructions = lambda text: setattr(mcp._lowlevel_server, "instructions", text)

    def run_tool(ctx, tool, fn, *a, label=None, store=None, path=None, key=None, names=None, **k):
        """key: wrap a list result as {key: result}. Every result may carry store_rules (see with_rules): the
        rules of `store` (or of `names`) and of every full store, the first time this caller and client meet
        them."""
        t0, who, r, err = time.monotonic(), None, None, ""
        try:
            who = svc.identity(ctx)
            if label and not who.run:          # a gateway's header (used as is) wins over the agent's label
                who = dataclasses.replace(who, run=svc.resolve_run(label, who))
            r = fn(who, *a, **k)
            if who.run and isinstance(r, dict) and "commit" in r:
                r["run"] = who.run
            out = {key: r} if key else r
            if isinstance(out, dict):
                svc.with_rules(who, [n for n in (names or [store]) if n in svc.stores], out)
            return out
        except StoreError as e:
            err = str(e)
            raise ToolError(err) from None   # SDK 2.x shows the model only ToolError text
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            log.exception("tool %s failed", tool)
            raise ToolError(f"internal error in {tool}; the service log has details") from None
        finally:
            if isinstance(r, dict):                   # a call by url= names its page only in the result
                store, path = store or r.get("store"), path or r.get("path")
            ok = "error" if err else "ok"
            svc.calls[(tool, ok)] = svc.calls.get((tool, ok), 0) + 1
            rec = {"event": "tool", "tool": tool, "ok": not err, "ms": int((time.monotonic() - t0) * 1000),
                   "user": who.name if who else None, "client": who.client if who else None,
                   "via": (who.via or None) if who else None, "store": store, "path": path,
                   "run": (who.run or None) if who else None}
            if isinstance(r, dict) and r.get("commit"):
                rec["commit"] = r["commit"]
            if err:
                rec["error"] = err[:200]
            phases = getattr(svc.phases, "ms", None)
            if phases:
                rec["phases"] = phases                # ms: wait, match, coverage, snippet, links
                svc.phases.ms = None
            audit.info(json.dumps(rec, separators=(",", ":")))

    @mcp.tool()
    def stores(ctx: Context) -> dict:
        """List this server's stores (other knowledge servers you are connected to have their own): kind
        (workspace = writable, mirror = read-only), whether it is writable, protected folders (changed only by pull
        request), whether it is searched by default, file count, size class, purpose, and its conventions and
        rules pages. Small stores may be cloned and grepped; search large ones here."""
        r = run_tool(ctx, "stores", svc.t_stores, key="stores")
        return {"instance": svc.instance, "note": instance_line(svc.instance), **r}

    @mcp.tool()
    def search(ctx: Context, query: str = "", stores: list[str] | None = None,
               filters: dict[str, str | list[str] | dict[str, str]] | None = None, path: str | None = None,
               changed_after: str | None = None, changed_before: str | None = None, limit: int = 10,
               links_to: str | None = None, filter: dict[str, str | list[str] | dict[str, str]] | None = None
               ) -> dict:
        """Ranked keyword search over this server's stores. Plain questions work: a page needn't have every word,
        but pages that have all of them (anywhere on the page) rank first, rare words count most, and words that
        are in most pages barely count. Use "quoted phrases" for exact sequences and `a OR b` for alternatives.
        One hit per page: the section with the most of the query, plus other matching sections in `also`;
        `matched` lists the query words the page has and `missing` the telling ones it lacks, so open a page that
        matches everything even if its title looks off. stores: which to search (default: the stores marked default). path: a folder prefix.
        filters: frontmatter fields: {"status": "running"}, {"status": ["open", "blocked"]}, or a range
        {"verified": {"before": "2026-10-01"}}. changed_after / changed_before: dates (YYYY-MM-DD) of the last
        commit. links_to: a page's path: only pages that link to it (backlinks, by relative link or [[wikilink]]).
        query may be empty when you narrow otherwise: filters alone look a page up by a field, e.g.
        filters={"number": "S-1042"} or {"aliases": "vpn"}, with no words to guess; matches come newest first.
        Returns store, path, heading, line range, snippet, revision, changed date and `url`."""
        return run_tool(ctx, "search", svc.t_search, query, stores, {**(filter or {}), **(filters or {})} or None,
                        limit, path, changed_after, changed_before, links_to, key="hits", names=stores)

    @mcp.tool()
    def read(ctx: Context, store: str | None = None, path: str | None = None, heading: str | None = None,
             lines: str | None = None, url: str | None = None, ref: str | None = None) -> dict:
        """Read a file with line numbers: whole, one section (heading='Runbooks', includes its sub-sections), a
        line range (lines='40-80', '120-' to the end, '-15' the first 15, or '82' for one line), or both (the
        lines within that section). Instead of store and path, url= takes a link a person pasted (to a page in a
        served store, with #L40-L80 or #heading) or the short form store:path#Heading; ref= is the same. Returns the revision to pass to edit or delete, and `url` / `url_latest`:
        links a person can open at that spot. A path given without its folder (incidents.md for
        team/incidents.md) is served when only one page matches; the result's `path` is the full one to edit."""
        return run_tool(ctx, "read", svc.t_read, store, path, heading, lines, url or ref, store=store, path=path)

    @mcp.tool(name="list")
    def list_files(ctx: Context, store: str | None = None, prefix: str = "") -> dict:
        """List files in a store (optionally under a path prefix): path, title, bytes, date last changed."""
        return run_tool(ctx, "list", svc.t_list, store, prefix, store=store, path=prefix or None, key="files")

    @mcp.tool()
    def edit(ctx: Context, revision: str = "", store: str | None = None, path: str | None = None,
             old: str | None = None, new: str | None = None,
             heading: str | None = None, lines: str | None = None, edits: list[Replacement] | None = None,
             run: str | None = None, old_string: str | None = None, new_string: str | None = None,
             old_text: str | None = None, new_text: str | None = None, propose: bool = False,
             url: str | None = None, ref: str | None = None, review: str | None = None,
             append: str | None = None, unappend: str | None = None, remove_others: bool = False) -> dict:
        """Replace exact text. `old` must occur exactly once, whitespace included, in the file or in the scope you
        give: the section under `heading`, or a line range from read (lines='40-80'). Quote raw text, without
        read's line numbers. For several changes to one page, send them together as edits=[{old, new, heading?,
        lines?}, ...]: applied in order as one commit, and if any fails nothing is saved. `revision` is what read
        returned; if someone changed other parts of the file since, the edit is merged with theirs (the result
        says `merged`); if they changed the same lines or lines next to them, it is refused: re-read and redo. append='<lines>': add
        lines at the end of the page, or of the section under `heading`, never refused for a conflict (logs,
        lists, table rows; they continue the list or table; start with a blank line only for a new paragraph of
        prose). Give append the revision you read: the result's `added_since` lists lines others added to that
        section before yours (`similar`: those sharing an identifier or most words with yours). Keep the earliest
        copy: only if one says what yours says, remove yours with unappend='<append_id>' (the result's), which
        needs no revision or path and never conflicts; never remove others' lines, and never a log line (each is
        its own entry). Appended lines stay in the order they landed; don't move them. An edit that deletes lines
        another author appended in the last 10 minutes is refused; remove_others=true is for a person tidying up.
        `run`: your task's run ID (or a label on your first write). old_string/new_string and old_text/new_text
        are accepted as names for old/new. Returns the new revision, commit and run ID, and a warning if the page is over its
        size budget. propose=true: don't change the page; open a pull request with the change for the store's
        owners (the only way to change a protected page) and return its link. url= (or ref=): a link a person
        pasted, instead of store and path; its #heading or #L40-L80 narrows the match. review='<what to check>':
        ask a person to look at this run's changes (listed by `reviews`, with a link)."""
        return run_tool(ctx, "edit", svc.t_edit, store, path, _first(old, old_string, old_text),
                        _first(new, new_string, new_text), revision, heading, lines, edits, propose, url or ref,
                        review, append, unappend, remove_others, label=run, store=store, path=path)

    @mcp.tool()
    def create(ctx: Context, store: str | None = None, path: str | None = None, content: str | None = None, run: str | None = None,
               propose: bool = False, review: str | None = None, files: list[NewPage] | None = None) -> dict:
        """Create a new .md file (refused if it exists). Start with frontmatter (title, type, status, verified)
        and a '## Status' section if it tracks something that changes. `run`: your task's run ID (or a label on
        your first write). propose=true: open a pull request instead (needed under a protected folder).
        review='<what to check>': ask a person to look at this run's changes (listed by `reviews`).
        files=[{path, content}, ...] (up to 500): create many pages as one commit, e.g. an import; pages that can't
        be created are listed in `refused` with the reason."""
        return run_tool(ctx, "create", svc.t_create, store, path, content, propose, review, files, label=run,
                        store=store, path=path)

    @mcp.tool()
    def delete(ctx: Context, path: str, revision: str, store: str | None = None, run: str | None = None,
               propose: bool = False, remove_others: bool = False) -> dict:
        """Delete a file you have read (revision from read). It stays in history and can be reverted.
        propose=true: open a pull request instead. Refused while the page holds lines another author appended
        in the last 10 minutes; remove_others=true is for a person deleting it on purpose."""
        return run_tool(ctx, "delete", svc.t_delete, store, path, revision, propose, remove_others, label=run,
                        store=store, path=path)

    @mcp.tool()
    def reviews(ctx: Context, store: str | None = None, done: str | None = None) -> dict:
        """What people are asked to look at in a store: open review requests (writes made with review=), each
        with who asked, what to check, the pages and a link to the changes; and open proposals (propose/*
        branches) with their pull request links. done='<key>': mark that request reviewed (recorded as you)."""
        return run_tool(ctx, "reviews", svc.t_reviews, store, done, store=store)

    @mcp.tool()
    def history(ctx: Context, store: str | None = None, path: str | None = None, author: str | None = None,
                run: str | None = None, session: str | None = None, limit: int = 20) -> dict:
        """Recent commits, newest first: who, which client, when, summary, run ID, session (older clients only).
        Filter by path, author, run (an ID, or a label to see every run ID issued from it) or session."""
        return run_tool(ctx, "history", svc.t_history, store, path, author, session, limit, run, store=store,
                        path=path, key="commits")

    @mcp.tool()
    def revert(ctx: Context, store: str | None = None, commits: list[str] | None = None, run: str | None = None,
               commit: str | None = None, since: str | None = None, session: str | None = None) -> dict:
        """Undo work as one new commit. Give exactly one of: `commits` (e.g. the ones your writes returned);
        `run` (every commit of that run ID); `commit` (one); `since` (that commit and every later one by the
        same author and client, which may include another session's); `session` (older clients). All or nothing:
        if later edits conflict, nothing changes. Returns the commits undone."""
        return run_tool(ctx, "revert", svc.t_revert, store, commit, since, session, commits, run, store=store)

    return mcp


def livez() -> bool:
    """The process can still start git (the 2026-12-03 outage was fork exhaustion)."""
    try:
        return subprocess.run(["git", "--version"], capture_output=True, timeout=5).returncode == 0
    except Exception:
        return False


def asgi(svc: Service, mcp: MCPServer):
    """The MCP app behind authentication; /livez, /healthz, /status and /metrics are open (LAN-only details)."""
    inner = mcp.streamable_http_app(json_response=True, transport_security=getattr(mcp, "_ws_transport_security", None),
                                    host="0.0.0.0")

    async def app(scope, receive, send):
        if scope["type"] == "http":
            p = scope["path"]
            if p == "/livez":
                ok = livez()
                return await PlainTextResponse("ok" if ok else "git cannot start",
                                               status_code=200 if ok else 503)(scope, receive, send)
            if p == "/healthz":
                ok, problems = svc.health()
                head = "ok" if ok else "syncing" if problems[0].startswith("syncing: ") else "unhealthy"
                return await PlainTextResponse("\n".join([head, *problems]), status_code=200 if ok else 503)(
                    scope, receive, send)
            if p == "/status":
                st = svc.status()
                return await JSONResponse(st, status_code=503 if st["phase"] == "syncing" else 200)(
                    scope, receive, send)
            if p == "/metrics":
                return await PlainTextResponse(svc.metrics(), media_type="text/plain; version=0.0.4")(
                    scope, receive, send)
            headers = {k.decode().lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
            try:
                caller = svc.auth.authenticate(headers)
            except ValueError as e:
                return await JSONResponse({"error": str(e)}, status_code=400)(scope, receive, send)
            if not caller:
                return await JSONResponse({"error": "unauthorized"}, status_code=401,
                                          headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
        await inner(scope, receive, send)
    return app


def default_data(stdio: bool) -> Path:
    """WS_DATA, else /data for the service, or a folder in the user's home for a personal (stdio) instance."""
    if os.environ.get("WS_DATA"):
        return Path(os.environ["WS_DATA"])
    if not stdio:
        return Path("/data")
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "workspace-mcp"


def local_author(repos: list[str] = ()) -> tuple[str, str]:
    """A personal instance's author: WS_USER (and WS_USER_EMAIL), else git's user.name and user.email as the
    person's own commits would get them (the config of a store's local repo, then global and system), else the
    login name."""
    if os.environ.get("WS_USER"):
        return os.environ["WS_USER"], os.environ.get("WS_USER_EMAIL", "")
    import tempfile

    def get(key, where):
        try:
            return subprocess.run(["git", "config", "--get", key], capture_output=True, text=True, timeout=10,
                                  cwd=where).stdout.strip()
        except Exception:
            return ""
    for where in [*[r for r in repos if os.path.isdir(r)], tempfile.gettempdir()]:
        name = get("user.name", where)
        if name:
            return name, get("user.email", where)
    return getpass.getuser(), ""


def from_env(stdio: bool = False) -> tuple[Service, list[str]]:
    """stdio: a personal instance, launched by its one user's MCP client. It uses that user's own git credentials
    (HOME is left alone), needs no tokens, and attributes every write to WS_USER (default: the login name)."""
    data = default_data(stdio)
    if not stdio:
        (data / "home").mkdir(parents=True, exist_ok=True)
        os.environ["HOME"] = str(data / "home")
    import tempfile
    keydir = Path(os.environ.get("WS_KEY_DIR", tempfile.gettempdir()))

    app = None
    if os.environ.get("WS_GITHUB_APP_ID"):
        app = GitHubApp(os.environ["WS_GITHUB_APP_ID"], decode_key(os.environ["WS_GITHUB_APP_KEY_B64"]),
                        os.environ.get("WS_GITHUB_API_URL", "https://api.github.com"))

    def ssh_command(store: str) -> str | None:
        """Per-store deploy key WS_GIT_SSH_KEY_B64_<STORE> (name upper-cased, - -> _), else WS_GIT_SSH_KEY_B64."""
        key = os.environ.get("WS_GIT_SSH_KEY_B64_" + store.upper().replace("-", "_")) or \
            os.environ.get("WS_GIT_SSH_KEY_B64")
        if not key:
            return None
        kf = keydir / f"ws_deploy_key_{store}"
        kf.write_bytes(base64.b64decode(key))
        kf.chmod(0o600)
        return (f"ssh -i {kf} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new "
                f"-o UserKnownHostsFile={data / 'known_hosts'}")

    def make_store(sp: StoreSpec, root: Path = data / "stores") -> Store:
        https = sp.repo.startswith("https://")
        return Store(sp.name, root / sp.name, sp.repo, sp.branch,
                     ssh_command=None if https else ssh_command(sp.name),
                     token=app.provider(sp.repo) if (https and app) else None,
                     open_pr=app.pr_opener(sp.repo) if (https and app) else None,
                     default_search=sp.default_search, instructions=sp.instructions, archived=sp.archived,
                     web_base=sp.web_url)

    static = {sp.name: sp for sp in parse_ws_stores(os.environ.get("WS_STORES", ""))}
    instance = os.environ.get("WS_INSTANCE") or ("personal" if stdio else "default")
    registry = None
    src = os.environ.get("WS_REGISTRY", "").strip()
    if src:
        if "://" in src or src.startswith("git@"):
            url, _, branch = src.partition("#")
            reg_store = make_store(StoreSpec("registry", url, branch or "main"), data)

            def registry():
                with reg_store.lock:
                    reg_store.ensure_clone()
                    reg_store.pull()
                return mine(load_registry(reg_store.path))
        else:
            def registry():
                return mine(load_registry(Path(src)))

        def mine(specs: list[StoreSpec]) -> list[StoreSpec]:
            registry.info = {"total": len(specs), "instance": sum(s.instance == instance for s in specs),
                             "instances": sorted({s.instance for s in specs})}
            return list({**static, **{s.name: s for s in specs if s.instance == instance}}.values())
    stores = {} if registry else {name: make_store(sp) for name, sp in static.items()}
    callers = None
    if os.environ.get("WS_CALLERS", "").strip():
        folder = Path(os.environ["WS_CALLERS"].strip())
        callers = lambda: load_callers(folder)
    elif src and ("://" in src or src.startswith("git@")):
        callers = lambda: load_callers(reg_store.path / "callers")       # pulled by registry() just before
    elif src:
        callers = lambda: load_callers(Path(src) / "callers")

    tokens = {k[9:].lower().replace("_", "-"): v for k, v in os.environ.items() if k.startswith("WS_TOKEN_") and v}
    gateways = {k[17:].lower().replace("_", "-"): v for k, v in os.environ.items()
                if k.startswith("WS_GATEWAY_TOKEN_") and v}
    jwt_cfg = None
    if os.environ.get("WS_JWT_JWKS_URL"):
        jwt_cfg = JwtConfig(os.environ["WS_JWT_JWKS_URL"], os.environ["WS_JWT_ISSUER"], os.environ["WS_JWT_AUDIENCE"],
                            os.environ.get("WS_JWT_USER_CLAIM", "sub"), name=os.environ.get("WS_JWT_NAME", "gateway"))
    try:
        auth = Auth(tokens or ({"local": secrets.token_hex(16)} if stdio else {}), {}, gateways, jwt_cfg,
                    os.environ.get("WS_USER_HEADER", "x-workspace-user").lower(),
                    os.environ.get("WS_CLIENT_HEADER", "x-workspace-client").lower(), callers_reloaded=bool(callers))
    except ValueError as e:
        raise SystemExit(str(e))
    hosts = [h.strip() for h in os.environ.get("WS_ALLOWED_HOSTS", "").split(",") if h.strip()]
    hosts += ["localhost:*", "127.0.0.1:*"]
    period = int(os.environ.get("WS_SYNC_SECONDS", "60"))
    delivery = os.environ.get("WS_RULES_DELIVERY", "both").strip().lower()
    if delivery not in RULES_DELIVERY:
        raise SystemExit(f"WS_RULES_DELIVERY must be one of {', '.join(RULES_DELIVERY)}, not {delivery!r}")
    try:
        caps = parse_client_caps(os.environ.get("WS_MAX_CHARS_CLIENT", ""))
    except ValueError as e:
        raise SystemExit(str(e))
    author = local_author([sp.repo.removeprefix("file://") for sp in static.values()]) if stdio else ("", "")
    svc = Service(stores, auth, int(os.environ.get("WS_MAX_CHARS", "18000")),
                  int(os.environ.get("WS_LARGE_FILES", "2000")), int(os.environ.get("WS_MUST_MAX_CHARS", "1500")),
                  index_path=str(data / "index" / "index.sqlite"),
                  instructions_max=int(os.environ.get("WS_INSTRUCTIONS_MAX_CHARS", "12000")),
                  health_max_age=float(os.environ.get("WS_HEALTH_MAX_AGE", max(300, 5 * period))),
                  make_store=make_store, registry=registry,
                  rules_delivery=delivery, client_caps=caps,
                  local_user=author[0] if stdio else None, local_email=author[1] if stdio else "",
                  instance=instance, callers=callers,
                  search_workers=int(os.environ.get("WS_SEARCH_WORKERS") or
                                     (0 if stdio else min(8, os.cpu_count() or 1))))
    return svc, hosts


def _try_lock(fh) -> bool:
    """An exclusive lock the OS drops when the process dies (flock). The service runs on Linux or macOS; on
    Windows, run it in Docker or WSL (clients on Windows are fine)."""
    try:
        import fcntl
    except ImportError:
        sys.exit("workspace-mcp runs on Linux or macOS. On Windows, run it in Docker or WSL; clients on Windows "
                 "connect to it as usual.")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def single_instance(data: Path):
    """One process per data dir: two would race on the same clones. Scale out by giving each instance its own
    stores, never by sharing a volume."""
    try:
        data.mkdir(parents=True, exist_ok=True)
        fh = open(data / ".lock", "a+")
    except PermissionError:
        uid = f"uid {os.getuid()}" if hasattr(os, "getuid") else "this user"
        raise SystemExit(f"{data} is not writable by {uid}: give the volume to that user (a new volume belongs "
                         f"to the image's user, 65534): docker run --rm --user 0 -v <volume>:{data}:nocopy "
                         f"--entrypoint chown <image> <uid>:<gid> {data}, and mount it with :nocopy (README: the "
                         f"data volume)")
    if not _try_lock(fh):
        fh.close()
        raise SystemExit(f"another workspace-mcp holds {data / '.lock'}")
    return fh


def parse_args(argv=None):
    ap = argparse.ArgumentParser(prog="workspace.server", description="workspace-mcp: knowledge stores over MCP")
    ap.add_argument("--version", action="version", version=f"workspace-mcp {VERSION}")
    ap.add_argument("--stdio", action="store_true",
                    help="serve one person over stdin/stdout (launched by their MCP client): no port, no token")
    ap.add_argument("--store", action="append", default=[], metavar="NAME=URL[#BRANCH]",
                    help="a store to serve (repeatable); adds to WS_STORES")
    return ap.parse_args(argv)


def main(argv=None):
    a = parse_args(argv)
    # stdout is the protocol channel under --stdio: logs go to stderr (basicConfig's default) either way.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        stream=sys.stderr)
    if a.store:
        os.environ["WS_STORES"] = ";".join(filter(None, [os.environ.get("WS_STORES", ""), *a.store]))
    lock = single_instance(default_data(a.stdio))
    svc, hosts = from_env(stdio=a.stdio)
    svc.index.warm()
    period = svc.sync_period = int(os.environ.get("WS_SYNC_SECONDS", "60"))
    gc_every = float(os.environ.get("WS_GC_HOURS", "24")) * 3600

    def loop():
        # The first sync (clone and index every store) runs here, not before the listener starts: on a large
        # store it can take minutes, and until it ends /livez answers, /healthz and /status say "syncing", and
        # a tool on a store still syncing says how long to wait.
        t0 = time.monotonic()
        svc.sync_all()
        log.info("first sync took %.1fs", time.monotonic() - t0)
        if not svc.stores:
            log.warning("serving no stores: %s", svc.empty_reason())
        last_gc = time.monotonic()
        while True:
            time.sleep(period)
            svc.sync_all()
            if time.monotonic() - last_gc > gc_every:
                svc.gc_all()
                last_gc = time.monotonic()
    threading.Thread(target=loop, daemon=True).start()
    if not (a.stdio or svc.auth.tokens or svc.auth.hashed or svc.auth.gateways or svc.auth.jwt):
        log.warning("no callers yet: add a caller file (callers/<name>.yaml) or a token; until then every call is "
                    "refused")
    if a.stdio:
        log.info("workspace-mcp %s over stdio for %s; first sync running", VERSION, svc.local_user)
        build_mcp(svc, hosts).run("stdio")
        svc.index.close()
        lock.close()
        return
    log.info("workspace-mcp %s listening on :8080; first sync running; auth: %s", VERSION, svc.auth.describe())
    uvicorn.run(asgi(svc, build_mcp(svc, hosts)), host="0.0.0.0", port=8080, log_level="warning",
                proxy_headers=True, forwarded_allow_ips="*")
    svc.index.close()
    lock.close()


if __name__ == "__main__":
    main()
