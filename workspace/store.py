"""Stores: git repos of markdown that the MCP service reads, searches and (for workspaces) writes.

The service is the only writer of a workspace store. Every write runs under the store's lock:
pull, check the caller's revision, change the file, commit as the caller, push, reindex.
A revision is the file's git blob hash, so one read from a local clone is valid too.

Who may see or call what is decided upstream, by the MCP gateway (or, without one, by who holds a token). The service
does not filter what a caller sees. It refuses writes only for reasons that hold whoever is calling: a mirror is
written only by its sync job, an archived store is read-only, and protected pages (a store's guidance pages and the
folders store.yaml lists) change only by a reviewed pull request (propose=true opens one).
No MCP code here; server.py wraps this.
"""
from __future__ import annotations

import base64, collections, contextlib, difflib, fnmatch, hashlib, logging, json, math, multiprocessing, os, re, \
    secrets, random, shutil, sqlite3, subprocess, tempfile, threading, time, urllib.parse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Callable

import yaml

HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
FENCE = re.compile(r"^\s*(```|~~~)")
# LF or CRLF line endings (pages are kept byte for byte, so a page saved on Windows keeps CRLF), and a UTF-8 BOM.
FRONTMATTER = re.compile(r"\A\ufeff?---\r?\n(.*?)\r?\n---\r?\n", re.S)


def line_endings(text: str) -> str:
    """'lf', 'crlf' or 'mixed' (or 'lf' for a text with no line breaks)."""
    crlf = text.count("\r\n")
    if not crlf:
        return "lf"
    return "crlf" if crlf == text.count("\n") else "mixed"

DEFAULT_PROTECTED = ("handbook/",)
DEFAULT_META_FIELDS = ("tags", "aliases", "owner", "owners", "system", "epic")
DEFAULT_BUDGET_KB = 20

log = logging.getLogger("workspace")


class StoreError(Exception):
    """A refusal the caller can act on; the message says what to do."""


class Stale(StoreError):
    """The page isn't what the caller read, or isn't there: the clone may be behind the remote."""


class Unchanged(Exception):
    """Inside a write: nothing to do (e.g. the lines to remove are already gone); the message says why."""


class PushRace(StoreError):
    """Another writer pushed first: fetch and redo the write on top of theirs."""


@dataclass
class Identity:
    name: str                      # the person or client: a gateway-asserted user (UPN), else the token's name
    client: str = "unknown"        # the client: gateway-asserted client ID, else MCP clientInfo.name
    session: str = ""              # MCP session id (2025-era clients only)
    run: str = ""                  # run ID: a gateway's X-Agent-Run header, else issued from the write's `run`
    via: str = ""                  # the gateway that asserted name and client ('' for a direct token)
    address: str = ""              # the author's email when known (a personal instance: git's user.email)

    @property
    def email(self) -> str:
        return self.address or (self.name if "@" in self.name else f"{self.name}@workspace.invalid")


def blob_hash(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def parse_frontmatter(text: str) -> dict:
    m = FRONTMATTER.match(text)
    if not m:
        return {}
    try:
        fm = yaml.safe_load(m.group(1))
        return fm if isinstance(fm, dict) else {}
    except yaml.YAMLError:
        return {}


def sections(text: str) -> list[dict]:
    """Split a page into heading sections. Each: heading, level, start, end (1-based, inclusive lines), body.
    The part before the first heading (after any frontmatter) is the lead, heading ''."""
    lines = text.split("\n")
    first = 0
    m = FRONTMATTER.match(text)
    if m:
        first = m.group(0).count("\n")
    out, fence = [], False
    cur = {"heading": "", "level": 0, "start": first + 1}
    for i in range(first, len(lines)):
        line = lines[i]
        if FENCE.match(line):
            fence = not fence
        h = None if fence else HEADING.match(line)
        if h:
            cur["end"] = i
            out.append(cur)
            cur = {"heading": h.group(2), "level": len(h.group(1)), "start": i + 1}
    cur["end"] = len(lines)
    out.append(cur)
    for s in out:
        s["body"] = "\n".join(lines[s["start"] - 1:s["end"]])
    return [s for s in out if s["body"].strip() or s["heading"]]


def section_lines(text: str, heading: str | None) -> list[str]:
    """The lines of a page, or of the section under `heading` (its body, sub-sections included); [] if the page
    has no such section."""
    rows = text.replace("\r\n", "\n").split("\n")
    if not heading:
        return rows
    try:
        lo, hi = section_span(text, heading)
    except StoreError:
        return []
    return rows[lo:hi]


def section_span(text: str, heading: str) -> tuple[int, int]:
    """Lines (1-based, inclusive) of the section under `heading`, including its sub-sections."""
    secs = sections(text)
    want = heading.strip().lstrip("#").strip().lower()
    hits = [i for i, s in enumerate(secs) if s["heading"].lower() == want]
    if not hits:
        raise StoreError(f"no heading {heading!r}; headings: {[s['heading'] for s in secs if s['heading']][:40]}")
    if len(hits) > 1:
        raise StoreError(f"heading {heading!r} appears {len(hits)} times, at lines "
                         f"{', '.join(str(secs[j]['start']) for j in hits)}; give lines='start-end' instead")
    i = hits[0]
    end = secs[i]["end"]
    for s in secs[i + 1:]:
        if s["level"] <= secs[i]["level"]:
            break
        end = s["end"]
    return secs[i]["start"], end


def heading_anchor(heading: str) -> str:
    """The anchor GitHub gives a heading: markup dropped, lower-cased, punctuation removed, spaces to '-'."""
    t = re.sub(r"`([^`]*)`", r"\1", heading)
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"<[^>]+>", "", t).strip().lower()
    return re.sub(r"[^\w\- ]", "", t).replace(" ", "-")


def heading_anchors(text: str) -> list[tuple[dict, str]]:
    """Each heading section with its anchor; a repeated anchor gets -1, -2, ... as on GitHub."""
    seen: Counter = Counter()
    out = []
    for sec in sections(text):
        if not sec["heading"]:
            continue
        base = heading_anchor(sec["heading"])
        out.append((sec, base if not seen[base] else f"{base}-{seen[base]}"))
        seen[base] += 1
    return out


WIKILINK = re.compile(r"\[\[([^\[\]|#]+)(?:#([^\[\]|]*))?(?:\|[^\[\]]*)?\]\]")
MDLINK = re.compile(r"\]\(<?([^)<>#\s]+\.md)>?(?:#[^)]*)?\)")


def page_links(rel: str, text: str) -> set[str]:
    """What a page links to, as index keys: a relative .md link as the store path it resolves to; a wikilink
    ([[Title]], [[Title#Heading]], [[Title|shown]]) as 'title:<title, lower-cased>', resolved at query time
    against titles, aliases and file names."""
    out = set()
    for target in MDLINK.findall(text):
        target = urllib.parse.unquote(target)
        if "://" in target:
            continue
        base = PurePosixPath("/") if target.startswith("/") else PurePosixPath("/" + rel).parent
        parts = []
        for part in (base / target.lstrip("/")).parts[1:]:
            if part == "..":
                parts = parts[:-1]
            elif part != ".":
                parts.append(part)
        out.add("/".join(parts))
    for title, _ in WIKILINK.findall(text):
        out.add("title:" + title.strip().lower())
    return out


def link_keys(rel: str, fm: dict, title: str) -> list[str]:
    """The keys that link to a page: its path, and 'title:' + its title, aliases and file name."""
    names = {title, PurePosixPath(rel).stem, *([fm["aliases"]] if isinstance(fm.get("aliases"), str) else
                                               fm.get("aliases") or [])}
    return [rel] + sorted({"title:" + str(n).strip().lower() for n in names if str(n).strip()})


def query_groups(q: str) -> list[list[str]]:
    """The query's terms, in order: each word or "quoted phrase" is one group; `a OR b` (OR in capitals) makes
    alternatives that fill one group. Terms are FTS5 strings (quoted, so nothing in them is an operator)."""
    groups: list[list[str]] = []
    join = False
    for phrase, word in re.findall(r'"([^"]*)"|([\w][\w.\-]*)', q):
        if word == "OR":
            join = bool(groups)
            continue
        text = phrase.replace('"', " ").strip() if phrase else word
        if not text or (word and len(word) < 2 and not word.isdigit()):
            continue
        term = '"' + text + '"'
        if join:
            groups[-1].append(term)
        elif not any(term in g for g in groups):
            groups.append([term])
        join = False
    if not groups:
        raise StoreError("empty query")
    return [list(dict.fromkeys(g)) for g in groups]


# Words a question is built from that never say which page answers: left out of ranking unless quoted or the
# query has nothing else, and not reported as matched or missing.
STOPWORDS = frozenset("""a about an and are as at be by can could do does for from had has have how i if in into is
it its me my of on or our should that the their them then there these they this to was we were what when where
which who why with would you your""".split())


def as_written(word: str) -> str | None:
    """An FTS5 query (for the unstemmed pgx) for a word's inflected forms, which match the word as written,
    unlike other words that only share its Porter stem: generated -> generate, generated, generates, generating
    (not general); contacts -> contact, contacts, contacted, ...; universe -> not universal. Derived words
    (configure/configuration) don't count as written either. None for a term that isn't one plain word (a
    phrase, apps-1, ddns.py): those match as written already."""
    w = word.lower()
    if not re.fullmatch(r"[^\W\d_]{2,}", w):
        return None
    base = w
    for suf, add in (("ies", "y"), ("es", ""), ("ed", ""), ("ing", ""), ("ly", ""), ("s", "")):
        if w.endswith(suf) and len(w) - len(suf) >= 3 and not (suf == "es" and not re.search(r"(s|x|z|ch|sh)es$", w)):
            base = w[:-len(suf)] + add
            break
    forms = {w, base} | {base + x for x in ("s", "es", "ed", "ing", "er", "ers", "ly", "e", "ed")}
    if base.endswith("e"):
        forms |= {base + "d", base[:-1] + "ing", base[:-1] + "er", base[:-1] + "ers"}
    if base.endswith("y"):
        forms |= {base[:-1] + "ies", base[:-1] + "ied", base[:-1] + "ier"}
    if len(base) >= 3 and base[-1] not in "aeiouwxy" and base[-2] in "aeiou" and base[-3] not in "aeiou":
        forms |= {base + base[-1] + x for x in ("ed", "ing", "er")}       # stop -> stopped, run -> running
    return " OR ".join(f'"{f}"' for f in sorted(forms))


# ---- secrets ----------------------------------------------------------------------------------------------------
# Refused on write. Agents are told never to write secret values; this catches the common formats when one does.
# A secret that reaches git needs a history rewrite (see the removal runbook), so refusing is far cheaper.

SECRET_PATTERNS = [
    ("private key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("API secret key", re.compile(r"\bsk-(?:ant-|proj-|live-)?[A-Za-z0-9_\-]{32,}")),
    ("Stripe key", re.compile(r"\b[rs]k_live_[0-9A-Za-z]{20,}")),
    ("JSON web token", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}")),
    ("Azure key", re.compile(r"(?:AccountKey|SharedAccessKey)=[A-Za-z0-9+/]{40,}={0,2}")),
    ("URL with a password", re.compile(r"\b[a-z][a-z0-9+.\-]*://[^\s:/@<>{}]+:[^\s:/@<>{}$]{6,}@[\w.\-]+")),
]
ASSIGNED = re.compile(r"(?i)\b(?:password|passwd|pwd|secret|token|api[_\-]?key|access[_\-]?key|client[_\-]?secret)"
                      r"\b\s*[:=]\s*[\"'`]?([^\s\"'`]{20,})")


# Connection strings (ADO.NET, ODBC, libpq keyword DSNs) carry short passwords that the generic rule above misses.
CONN_SERVER = re.compile(r"(?i)(?:^|[\s;\"'`(])(?:server|data source|host|hostaddr|address|addr)\s*=")
CONN_PASSWORD = re.compile(r"(?i)(?:^|[\s;\"'`(])(?:password|pwd)\s*=\s*(?:\{([^}]*)\}|\"([^\"]*)\"|'([^']*)'|([^;\s\"'`)]*))")


def _placeholder(v: str) -> bool:
    """<from vault>, ${VAR}, $(VAR), %VAR%, {{var}}, xxxx, ****, ..., or an ENV_VAR-style name."""
    return bool(re.search(r"[<>$%]|\{\{|x{4,}|\*{3,}|\.\.\.", v, re.I) or re.fullmatch(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+", v))


def _connection_password(line: str) -> bool:
    if not CONN_SERVER.search(line):
        return False
    for m in CONN_PASSWORD.finditer(line):
        v = next((g for g in m.groups() if g is not None), "")
        if len(v) >= 6 and not _placeholder(v):
            return True
    return False


def _entropy(s: str) -> float:
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in Counter(s).values())


def find_secrets(new: str, old: str = "", extra: list[tuple[str, re.Pattern]] | None = None) -> list[str]:
    """Kinds of secret found in lines of `new` that are not in `old`, so a line already on the page never blocks
    an unrelated edit. Placeholder values (<token>, xxxx, ${VAR}, paths) are not secrets. extra: a store's own
    (kind, pattern) pairs, from store.yaml secret_scan.patterns."""
    seen, kinds = set(old.split("\n")), []
    for line in new.split("\n"):
        if line in seen:
            continue
        for kind, rx in [*SECRET_PATTERNS, *(extra or [])]:
            if rx.search(line) and kind not in kinds:
                kinds.append(kind)
        if "connection string password" not in kinds and _connection_password(line):
            kinds.append("connection string password")
        for m in ASSIGNED.finditer(line):
            v = m.group(1)
            if (re.search(r"\d", v) and re.search(r"[A-Za-z]", v) and _entropy(v) >= 3.5
                    and not re.search(r"[<>{}$/]|x{4,}|\.\.\.", v) and "assigned secret" not in kinds):
                kinds.append("assigned secret")
    return kinds


# ---- push failures ----------------------------------------------------------------------------------------------
# Only a race is worth retrying. Every other failure needs the operator, so the agent is told not to retry.

PUSH_FAILURES = [
    ("race", re.compile(r"fetch first|non-fast-forward|stale info|cannot lock ref|failed to update ref", re.I),
     "another writer changed the store first"),
    ("ownership", re.compile(r"dubious ownership|safe\.directory", re.I),
     "git refuses the repository because another user owns it (safe.directory)"),
    ("permission", re.compile(r"permission denied|permission to .* denied|access denied|authentication failed|"
                              r"could not read username|invalid username or password|\b40[13]\b|"
                              r"protected branch|GH0\d\d|ruleset|hook declined|not allowed to push|denied", re.I),
     "the remote refused the push: credentials, write access, or a branch rule"),
    ("network", re.compile(r"could not resolve|connection refused|connection reset|timed out|network is unreachable|"
                           r"failed to connect|unable to access|no route to host|early eof|"
                           r"remote end hung up|could not read from remote", re.I),
     "the remote can't be reached"),
]


def git_cause(stderr: str, limit: int = 200) -> str:
    """git's own one-line reason: its first 'fatal:' line, else the server's ('remote: error: ...', e.g. a branch
    rule), else the refused ref ('! [remote rejected] ...'), else the first 'error:' line, else the last line.
    Whitespace collapsed; past limit, cut at a word and marked with '…'."""
    lines = [l.strip() for l in (stderr or "").splitlines() if l.strip()]
    pick = (next((l for l in lines if l.startswith("fatal:")), None)
            or next((l for l in lines if re.match(r"remote: (error|fatal):", l)), None)
            or next((l for l in lines if l.startswith("! [")), None)
            or next((l for l in lines if l.startswith("error:")), None)
            or (lines[-1] if lines else ""))
    pick = re.sub(r"\s+", " ", pick)
    if len(pick) <= limit:
        return pick
    cut = pick[:limit - 1]
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut) + "…"


def push_failure(stderr: str) -> tuple[str, str]:
    """(reason, what it means) for git push's error output; reason is race, ownership, permission, network or
    other."""
    for reason, rx, meaning in PUSH_FAILURES:
        if rx.search(stderr or ""):
            return reason, meaning
    return "other", "git push failed"


# ---- stores -----------------------------------------------------------------------------------------------------

def _manifest_defaults(m) -> dict:
    m = m if isinstance(m, dict) else {}
    m.setdefault("kind", "mirror")
    if not isinstance(m.get("search"), dict):
        m["search"] = {}
    return m


@dataclass
class Store:
    name: str
    path: Path
    remote: str | None = None          # None: local only (tests); otherwise pull/push to origin
    branch: str = "main"
    ssh_command: str | None = None     # GIT_SSH_COMMAND for this store's deploy key (one key per repo on GitHub)
    token: Callable[[], str] | None = None   # HTTPS token provider (a GitHub App installation token)
    default_search: bool | None = None # from the registry; None: store.yaml search.default, else True
    instructions: str | None = None    # 'full' or 'summary'; None: store.yaml, else by default_search
    archived: bool = False             # from the registry: served read-only
    lock: threading.RLock = field(default_factory=threading.RLock)
    health: dict = field(default_factory=dict)   # last sync / push outcomes, for /healthz and /metrics
    open_pr: Callable[[str, str, str, str], str] | None = None  # (head, base, title, body) -> PR URL (GitHub App)
    web_base: str | None = None        # from the registry's web_url: where people view the repo
    served: str | None = None          # the last commit known to be on the remote: reads come from it, lock-free
    others_writing: bool = False       # a sync since start brought commits this instance didn't make

    def _env(self, extra: dict | None = None) -> dict:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        if self.ssh_command:
            env["GIT_SSH_COMMAND"] = self.ssh_command
        if self.token:
            basic = base64.b64encode(f"x-access-token:{self.token()}".encode()).decode()
            env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
                        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"})
        return {**env, **(extra or {})}

    # ---- git ---------------------------------------------------------------------------------
    def git(self, *args: str, env: dict | None = None, check: bool = True, remote: bool = False,
            input: str | None = None) -> str:
        """remote=True adds the store's credentials (only fetch needs them here; push and clone build their own)."""
        base = self._env() if remote else {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        r = subprocess.run(["git", "-C", str(self.path), *args], capture_output=True, text=True,
                           env={**base, **(env or {})}, input=input)
        if check and r.returncode:
            raise StoreError(f"git {args[0]} failed: {r.stderr.strip()[-400:]}")
        return r.stdout

    def git_bytes(self, *args: str, env: dict | None = None, input: bytes | None = None) -> bytes:
        """git for page content: bytes both ways. Text mode turns CRLF into LF on read (every OS) and LF into
        CRLF on write (Windows), which would change a page and break its revision."""
        r = subprocess.run(["git", "-C", str(self.path), *args], capture_output=True,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}, input=input)
        if r.returncode:
            raise StoreError(f"git {args[0]} failed: {r.stderr.decode('utf-8', 'replace').strip()[-400:]}")
        return r.stdout

    def ensure_clone(self):
        if not (self.path / ".git").exists():
            if not self.remote:
                raise StoreError(f"store {self.name}: no clone at {self.path} and no remote")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # core.symlinks=false: a symlink in the repo is checked out as a small text file, never followed.
            # core.autocrlf=false: files are checked out byte for byte, so a revision (the blob hash) matches.
            r = subprocess.run(["git", "clone", "-q", "-c", "core.symlinks=false", "-c", "core.autocrlf=false",
                                "--branch", self.branch,
                                self.remote, str(self.path)], capture_output=True, text=True, env=self._env())
            if r.returncode:
                raise StoreError(f"clone of {self.name} failed: {r.stderr.strip()[-400:]}")
        self.configure()

    def configure(self):
        """Clone settings the service relies on, applied to old clones too: no symlinks; no line-ending
        conversion (a page's revision is its blob hash, so the file on disk must be the blob, on Windows too); and
        no automatic maintenance (its background processes outlive the git call; the service runs gc on a
        schedule)."""
        want = {"core.symlinks": "false", "core.autocrlf": "false", "core.eol": "lf", "gc.auto": "0",
                "maintenance.auto": "false", "gc.autoDetach": "false"}
        recheckout = False
        for k, v in want.items():
            if self.git("config", "--get", k, check=False).strip() != v:
                self.git("config", k, v)
                recheckout |= k in ("core.autocrlf", "core.eol")
        if recheckout and self.git("rev-parse", "-q", "--verify", "HEAD", check=False).strip():
            self.git("checkout-index", "-f", "-a")        # rewrite files a converting checkout left as CRLF

    def gc(self):
        with self.lock:
            self.git("gc", "--quiet")

    def head(self) -> str:
        return self.git("rev-parse", "HEAD").strip()

    def pull(self) -> bool:
        """Fast-forward to the remote. Returns True if HEAD moved."""
        if not self.remote:
            return False
        before, known = self.head(), self.served
        self.git("fetch", "-q", "origin", self.branch, remote=True)
        self.git("reset", "-q", "--hard", f"origin/{self.branch}")   # the service never keeps unpushed work
        self.served = self.head()
        if known and self.served != known:               # served holds only commits on the remote: its own
                                                         # pushes are there already; an unpushed commit isn't
            self.others_writing = True
        return self.served != before

    # ---- manifest & protection ---------------------------------------------------------------
    def manifest(self) -> dict:
        f = self.path / "store.yaml"
        if f.is_symlink():
            raise StoreError(f"store {self.name}: store.yaml is a symlink")
        try:
            return _manifest_defaults(yaml.safe_load(f.read_text(encoding="utf-8")) if f.exists() else {})
        except yaml.YAMLError as e:
            where = getattr(e, "problem_mark", None)
            raise StoreError(f"store {self.name}: store.yaml is not valid YAML"
                             + (f" (line {where.line + 1})" if where else "") + f": {getattr(e, 'problem', e)}. "
                             f"Its owners must fix it by pull request.") from None

    def protected_prefixes(self, m: dict | None = None) -> list[str]:
        """Folders (ending in /) and pages no one changes through the service: store.yaml `protected` (default
        handbook/), the guidance pages it names, and, from the older format, every folder with an access.paths
        rule."""
        m = m or self.manifest()
        out = list(m["protected"] if isinstance(m.get("protected"), list) else DEFAULT_PROTECTED)
        out += [str(m[k]) for k in ("conventions", "rules") if m.get(k)]
        legacy = (m.get("access") or {}).get("paths") if isinstance(m.get("access"), dict) else None
        out += list(legacy or {})
        return sorted({str(p).lstrip("/") for p in out if p})

    def is_protected(self, rel: str, m: dict | None = None) -> bool:
        return any(rel == p or (p.endswith("/") and rel.startswith(p)) for p in self.protected_prefixes(m))

    def writable(self) -> bool:
        return self.read_only_reason() is None

    def read_only_reason(self, m: dict | None = None) -> str | None:
        """Why the store can't be written, in words that say how to change it; None if it can."""
        m = m or self.manifest()
        if self.archived:
            return f"store {self.name} is archived and read-only (the registry marks it archived)"
        if m["kind"] == "workspace":
            return None
        if not (self.path / "store.yaml").exists():
            return (f"store {self.name} is a mirror: it has no store.yaml, and a store without one is a read-only "
                    f"mirror. To make it writable, copy provision/store-template/ into the repo, or add a "
                    f"store.yaml with kind: workspace")
        if m["kind"] == "mirror":
            return (f"store {self.name} is a mirror (kind: mirror in store.yaml); mirrors are written only by their "
                    f"sync job. To make it writable, set kind: workspace")
        return (f"store {self.name} is read-only: store.yaml has kind: {m['kind']!r}, and only kind: workspace "
                f"is writable")

    def require_write(self, rel: str | None = None):
        m = self.manifest()
        why = self.read_only_reason(m)
        if why:
            raise StoreError(why)
        if rel and self.is_protected(rel, m):
            raise StoreError(f"{rel} is protected in store {self.name}: it changes only by a reviewed pull request. "
                             f"To propose a change, send the same call with propose=true: it opens a pull request "
                             f"for the store's owners instead of changing the page.")

    def must_section(self, rel: str) -> str:
        """The body of a page's '## Must' section (heading line dropped), or '' if it has none. Two such sections
        raise StoreError: the owner must make it unambiguous."""
        text, _ = self.read_raw(rel)
        try:
            lo, hi = section_span(text, "Must")
        except StoreError as e:
            if str(e).startswith("no heading"):
                return ""
            raise
        return "\n".join(text.split("\n")[lo:hi]).replace("\r", "").strip()

    def budget_bytes(self) -> int:
        return int(float(self.manifest().get("page_budget_kb") or DEFAULT_BUDGET_KB) * 1024)

    # ---- files -------------------------------------------------------------------------------
    def safe(self, path: str) -> Path:
        """A path inside the store that is a regular .md file or doesn't exist yet. Nothing along it may be a
        symlink: a store repo is written by people the service doesn't vouch for, and a link could point at the
        service's own environment or keys."""
        if not path or not str(path).strip():
            raise StoreError("give the path of the page (e.g. 'notes/page.md')")
        p = PurePosixPath(path.strip().replace("\\", "/").lstrip("/"))   # a Windows client's notes\a.md
        if not str(p) or str(p) == "." or p.is_absolute() or ".." in p.parts or p.parts[0] == ".git" \
                or p.suffix != ".md":
            raise StoreError(f"bad path {path!r}: use a relative .md path inside the store")
        cur = self.path
        for part in p.parts:
            cur = cur / part
            if cur.is_symlink():
                raise StoreError(f"bad path {path!r}: it is or passes through a symlink, which the service never "
                                 f"follows")
        return self.path / p

    def rel(self, path: str) -> str:
        """The store-relative path git and callers use: '/'-separated on every OS."""
        return self.safe(path).relative_to(self.path).as_posix()

    def files(self) -> list[str]:
        """Tracked regular .md files: no symlinks (git mode 120000) and no submodules."""
        out = []
        for rec in self.git("ls-files", "-s", "-z", "--", "*.md").split("\0"):
            meta, _, rel = rec.partition("\t")
            if rel and meta.split(" ")[0] in ("100644", "100755"):
                out.append(rel)
        return sorted(out)

    def read_raw(self, path: str) -> tuple[str, str]:
        f = self.safe(path)
        if not f.is_file():
            raise self.missing(path)
        data = f.read_bytes()
        return data.decode("utf-8"), blob_hash(data)

    def read_served(self, path: str) -> tuple[str, str, str]:
        """(text, revision, commit) of a page as last pushed or pulled, without the store lock: a write holds the
        lock through its fetch and push, and its working tree is mid-change until then. A store with no remote
        (a personal instance on a local clone) reads its working tree, under the lock."""
        commit = self.served
        if self.remote and commit:
            rel = self.rel(path)
            try:
                meta = self.git("ls-tree", "-z", commit, "--", rel).split("\0")[0]
                mode, _, blob = meta.partition("\t")[0].partition(" blob ")
                if mode not in ("100644", "100755"):
                    raise self.missing(path)
                return self.git_bytes("cat-file", "blob", blob).decode("utf-8"), blob, commit
            except Stale:
                raise
            except StoreError:                           # e.g. gc repacking under the reader: read under the lock
                pass
        with self.lock:
            text, rev = self.read_raw(path)
            return text, rev, self.head()

    def near(self, path: str) -> tuple[list[str], bool]:
        """Pages the caller may have meant by a path that isn't there, and whether they are the same path inside
        a folder (incidents.md -> team/incidents.md) rather than the same name elsewhere."""
        want = str(path).strip().lstrip("/")
        name = want.rsplit("/", 1)[-1].lower()
        try:
            paths = (self.git("ls-tree", "-r", "-z", "--name-only", self.served).split("\0") if self.remote
                     and self.served else self.files())
        except StoreError:
            paths = []
        inside = [p for p in paths if p.endswith("/" + want)]
        return inside or [p for p in paths if p.rsplit("/", 1)[-1].lower() == name and p != want], bool(inside)

    def resolve(self, path: str) -> str | None:
        """The one page `path` names inside a folder, if exactly one does: what read serves for it."""
        near, inside = self.near(path)
        return near[0] if inside and len(near) == 1 else None

    def missing(self, path: str) -> Stale:
        """No such page: suggest pages the caller may have meant (a path relative to a folder, or the same name
        elsewhere). Once other writers have been seen, say when the clone last caught up with the remote."""
        want = str(path).strip().lstrip("/")
        near, _ = self.near(path)
        msg = f"no file {want!r} in store {self.name}"
        if near:
            msg += f". Did you mean {' or '.join(repr(p) for p in near[:3])}?"
        synced = self.health.get("sync_ok") if self.remote and self.others_writing else None
        if synced:
            msg += (f" (this instance last synced from the remote {int(time.time() - synced)} s ago: a page "
                    f"another writer added since then appears after the next sync)")
        return Stale(msg)

    # ---- writes ------------------------------------------------------------------------------
    @staticmethod
    def _trailers(who: Identity) -> str:
        return (f"\n\nClient: {who.client}" + (f"\nVia: {who.via}" if who.via else "")
                + (f"\nSession: {who.session}" if who.session else "") + (f"\nRun: {who.run}" if who.run else ""))

    @staticmethod
    def _author_env(who: Identity) -> dict:
        return {"GIT_AUTHOR_NAME": who.name, "GIT_AUTHOR_EMAIL": who.email,
                "GIT_COMMITTER_NAME": "workspace-mcp", "GIT_COMMITTER_EMAIL": "workspace-mcp@workspace.invalid"}

    @staticmethod
    def review_note(note: str | None) -> str:
        """A review request is one line: it becomes a Review-Requested: trailer."""
        note = re.sub(r"\s+", " ", note or "").strip()
        if len(note) > 200:
            raise StoreError("review must be one line saying what to check (up to 200 characters)")
        return note

    def _commit(self, who: Identity, message: str, trailers: str = "", allow_empty: bool = False) -> str:
        self.git("commit", "-q", "--no-verify", *(["--allow-empty"] if allow_empty else []), "-m",
                 message + self._trailers(who) + trailers, env=self._author_env(who))
        commit = self.head()
        if self.remote:
            r = subprocess.run(["git", "-C", str(self.path), "push", "-q", "origin", f"HEAD:{self.branch}"],
                               capture_output=True, text=True, env=self._env())
            if r.returncode:
                log.warning("push %s failed: %s", self.name, r.stderr.strip()[-400:])
                self.git("reset", "-q", "--hard", f"origin/{self.branch}")
                raise self.push_error(r.stderr)
            self.health["push_ok"] = time.time()
            self.served = commit
        return commit

    def _attempts(self, write: Callable[[], dict], fetch_first: bool = False, tries: int = 6) -> dict:
        """Run a write (check, change, commit, push) under the lock against the local clone, without fetching
        first. If another writer pushed first, fetch and run it again on top of theirs, so changes to other pages
        (or other parts of the page) don't come back as refusals. A page that looks changed or missing is checked
        against the remote once before the caller is told."""
        fresh = fetch_first or not self.remote
        if fetch_first:
            self.pull()
        last: StoreError | None = None
        for n in range(tries):
            try:
                return write()
            except PushRace as e:
                last = e
                if n == tries - 1:
                    break
                # Back off at random before fetching: a writer that pushes back to back would otherwise win
                # every race against one that must fetch first (another instance, or a person's push).
                time.sleep(random.uniform(0, 0.1 * 2 ** n))
            except Stale:
                if fresh:
                    raise
            self.pull()
            fresh = True
        raise last or StoreError("write failed")

    def push_error(self, stderr: str, what: str = "nothing was saved") -> StoreError:
        """Record a failed push and say what the agent should do: re-read and redo after a race; otherwise stop,
        because retrying can't help until the operator fixes the service."""
        reason, meaning = push_failure(stderr)
        if reason == "race":
            self.health["push_races"] = self.health.get("push_races", 0) + 1        # another writer won: benign
            return PushRace(f"push refused: {meaning}; {what}. Re-read the file and redo the change.")
        self.health.update(push_failed=time.time(), push_reason=reason, push_error=git_cause(stderr))
        return StoreError(f"the service can't write to store {self.name}: {meaning} ({reason}); {what}. Retrying "
                          f"won't help. Tell the user that the service's operator must fix it (its /status shows "
                          f"the reason).")

    def _blob_at(self, commit: str, rel: str) -> str:
        return self.git("rev-parse", "-q", "--verify", f"{commit}:{rel}", check=False).strip()

    def stale_error(self, rel: str, expected: str, overlap: bool = False, added: list[str] | None = None) -> Stale:
        """The current revision is not echoed: the agent must read the file again, so a passing check means it
        saw the current text. (An edit whose text nobody else touched is merged instead: see edit.)"""
        who = self.changed_by(rel, expected)
        by = f" (changed by {', '.join(who[:3])})" if who else ""
        if added is not None:                            # both sides only added lines, at the same place
            shown = "; ".join(repr(line) for line in added[-10:]) + (f" (and {len(added) - 10} more)"
                                                                      if len(added) > 10 else "")
            return Stale(f"{rel} changed since you read it{by}: others added lines at the same place as yours, so "
                         f"which goes first is unclear. They added: {shown}. If one of them is what you meant to "
                         f"add, there is nothing to do. To add a line to a list, table or log, use edit with "
                         f"append='<lines>' (heading= for the end of a section) and your revision; to add it at this "
                         f"exact place, read the page again and redo the edit.")
        what = ", and the change overlaps the text you are changing" if overlap else ""
        return Stale(f"{rel} changed since you read it{by}{what}. Read it again (the section you are changing is "
                     f"enough) and redo the edit with the revision that read returns.")

    def changed_by(self, rel: str, revision: str) -> list[str]:
        """Authors of the page's commits since `revision` (newest first, up to its last 10 commits)."""
        who: list[str] = []
        try:
            for c in self.history(rel, limit=10):
                if self._blob_at(c["commit"], rel) == revision:
                    break
                if c["author"] not in who:
                    who.append(c["author"])
        except StoreError:
            pass
        return who

    def past_version(self, rel: str, revision: str, depth: int = 500) -> bytes | None:
        """The page's text at `revision`, if that was its content at one of its last `depth` commits."""
        if not re.fullmatch(r"[0-9a-f]{40}", revision or "") or not revision.strip("0"):
            return None                                  # all zeros: git's "no file" in a creation
        raw = self.git("log", "--no-abbrev", "--raw", "--no-renames", "--format=", "-n", str(depth), "--", rel,
                       check=False)
        if not any(revision in line.split("\t")[0].split()[2:4] for line in raw.splitlines() if line.startswith(":")):
            return None
        return self.git_bytes("cat-file", "blob", revision)

    def own_run_since(self, rel: str, revision: str, who: Identity, depth: int = 50) -> bool:
        """True if `revision` was this file's content at some commit and every later commit to the file belongs
        to the caller's run. Agents send several edits to one page at once; each one after the first carries a
        revision the agent itself made stale."""
        if not who.run or not re.fullmatch(r"[0-9a-f]{40}", revision or ""):
            return False
        for c in self.history(rel, limit=depth):
            if self._blob_at(c["commit"], rel) == revision:
                return True
            if c["run"] != who.run:
                return False
        return False

    def _write_locked(self, who: Identity, rel: str, text: str | None, expected: str | None, message: str,
                      must_not_exist: bool = False, review: str | None = None) -> dict:
        """Under the lock, after a pull. text=None deletes."""
        f = self.safe(rel)
        exists, old = f.is_file(), ""
        if must_not_exist and exists:
            raise StoreError(f"{rel} already exists; read it and use edit")
        if not must_not_exist:
            if not exists:
                raise self.missing(rel)
            old_bytes = f.read_bytes()
            old = old_bytes.decode("utf-8", "replace")
            if blob_hash(old_bytes) != expected:
                raise self.stale_error(rel, expected or "")
        self._scan(text, old)
        if text is None:
            self.git("rm", "-q", "--", rel)
        else:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(text.encode())                 # as is: text mode would write CRLF on Windows
            self.git("add", "--", rel)
        if not self.git("status", "--porcelain", "--", rel).strip():
            raise StoreError("no change: the new content equals the current content")
        note = self.review_note(review)
        commit = self._commit(who, message, f"\nReview-Requested: {note}" if note else "")
        out = {"path": rel, "revision": None if text is None else blob_hash(text.encode()), "commit": commit[:12],
               **(self.links(rel, commit) if text is not None else self.commit_url(commit))}
        if note:
            req = next((r for r in self.reviews() if commit[:12] in r["commits"]), {})
            out["review"] = {"requested": note, "key": req.get("key"), **({"compare": req["compare"]}
                                                                          if req.get("compare") else {}),
                             "note": "Listed by `reviews` until a person marks it done. Give the user the link."}
        if text is not None:
            size, budget = len(text.encode()), self.budget_bytes()
            if size > budget:
                over = f"page is {size // 1024} KB, over the store's {budget // 1024} KB budget: "
                if self.is_log(rel, text):                       # a log's own history has nowhere further to go
                    stem = rel[:-7] if rel.endswith("-log.md") else rel[:-3]
                    archive = f"{stem}-to-{time.strftime('%Y-%m')}-log.md"   # still *-log.md: a log, demoted
                    out["warning"] = over + (f"move its oldest entries to {archive} (frontmatter type: log, "
                                             f"status: archived) and link that page from this one's intro")
                else:
                    out["warning"] = over + f"move history or logs to {rel[:-3]}-log.md, or split the page"
        return out

    def secret_patterns(self, m: dict | None = None) -> list[tuple[str, re.Pattern]]:
        """store.yaml `secret_scan: {patterns: [regex, ...]}`: the store's own extra patterns. A pattern that
        doesn't compile is logged and skipped; the built-in scan still runs."""
        cfg = (m or self.manifest()).get("secret_scan")
        out = []
        for i, rx in enumerate(cfg.get("patterns") or [] if isinstance(cfg, dict) else []):
            try:
                out.append((f"store pattern {i + 1}", re.compile(str(rx))))
            except re.error as e:
                log.error("store %s: secret_scan pattern %d does not compile: %s", self.name, i + 1, e)
        return out

    def _scan(self, text: str | None, old: str):
        m = self.manifest()
        cfg = m.get("secret_scan", True)
        if text is not None and cfg is not False and not (isinstance(cfg, dict) and cfg.get("enabled") is False):
            kinds = find_secrets(text, old, self.secret_patterns(m))
            if kinds:
                raise StoreError(f"refused: the new text looks like it holds a secret ({', '.join(kinds)}). Never "
                                 f"write secret values; name where the secret lives instead (e.g. its vault path).")

    def web_url(self) -> str | None:
        """The repo's web page: the registry's web_url, else from the remote (https, ssh:// or scp-style); None
        for a local remote."""
        if self.web_base:
            return self.web_base.rstrip("/")
        r = self.remote or ""
        if r.startswith("git@"):
            host, _, path = r[4:].partition(":")
        elif r.startswith(("https://", "ssh://")):
            u = urllib.parse.urlparse(r)
            host, path = u.hostname or "", u.path
        else:
            return None
        host = "github.com" if host == "ssh.github.com" else host
        return f"https://{host}/{path.strip('/').removesuffix('.git')}"

    def links(self, rel: str, commit: str, text: str | None = None, lines: tuple[int, int] | None = None,
              heading: str | None = None) -> dict:
        """Links a person can open: `url`, the page at `commit` (a permalink), and `url_latest`, on the branch.
        A section (heading) opens rendered at its heading; a line range opens as source with the lines marked
        (rendered markdown has no line anchors), and its url_latest opens rendered at the section it starts in.
        Empty without a web address (a local remote)."""
        web = self.web_url()
        if not web:
            return {}
        anchor = None
        if text is not None and (heading or lines):
            secs = heading_anchors(text)
            want = (heading or "").strip().lstrip("#").strip().lower()
            for sec, a in secs:
                if (heading and sec["heading"].lower() == want) or (not heading and sec["start"] <= lines[0]):
                    anchor = a
                    if heading:
                        break
        elif heading:
            anchor = heading_anchor(heading)
        path = urllib.parse.quote(rel)
        url = f"{web}/blob/{commit}/{path}"
        if lines and not heading:
            url += f"?plain=1#L{lines[0]}-L{lines[1]}"
        elif anchor:
            url += f"#{anchor}"
        latest = f"{web}/blob/{urllib.parse.quote(self.branch, safe='/')}/{path}" + (f"#{anchor}" if anchor else "")
        return {"url": url, "url_latest": latest}

    def commit_url(self, commit: str) -> dict:
        web = self.web_url()
        return {"url": f"{web}/commit/{commit}"} if web else {}

    def propose(self, who: Identity, path: str, change: Callable[[str | None], str | None], revision: str | None,
                message: str, create: bool = False) -> dict:
        """Commit a change to a proposal branch instead of the store's branch, and open a pull request for the
        store's owners (with a GitHub App) or return the link that opens one. This is how anyone changes a
        protected page through the service; it works for any page. One branch per run, so every proposal in a
        task lands in one pull request. change(old text, or None if the file is absent) -> new text (None
        deletes). revision: what the caller read, on the store's branch or on the proposal branch."""
        rel = self.rel(path)
        if self.manifest()["kind"] != "workspace":
            raise StoreError(f"store {self.name} is a mirror; change its source instead")
        if self.archived:
            raise StoreError(f"store {self.name} is archived and read-only")
        tag = re.sub(r"[^A-Za-z0-9._-]+", "-", who.run or f"{who.name}-{secrets.token_hex(3)}").strip("-.")
        branch = f"propose/{tag}"
        with self.lock:
            self.pull()
            ref = f"refs/remotes/origin/{branch}" if self.remote else f"refs/heads/{branch}"
            if self.remote:
                self.git("fetch", "-q", "origin", f"+refs/heads/{branch}:{ref}", remote=True, check=False)
            tip = self.git("rev-parse", "-q", "--verify", ref, check=False).strip()
            start = tip or self.head()
            blob = self._blob_at(start, rel)
            if create and blob:
                raise StoreError(f"{rel} already exists" + (" on the proposal branch" if tip else "")
                                 + "; read it and use edit")
            if not create:
                if not blob:
                    raise StoreError(f"no file {rel!r} in store {self.name}")
                if revision not in {blob, self._blob_at("HEAD", rel)}:
                    raise self.stale_error(rel, revision or "")
            old = self.git_bytes("cat-file", "blob", blob).decode("utf-8") if blob else None
            text = change(old)
            self._scan(text, old or "")
            idx = Path(tempfile.mkdtemp(prefix="ws-idx-")) / "index"
            try:
                env = {"GIT_INDEX_FILE": str(idx)}
                self.git("read-tree", start, env=env)
                if text is None:
                    self.git("update-index", "--force-remove", "--", rel, env=env)
                else:
                    new_blob = self.git_bytes("hash-object", "-w", "--stdin", input=text.encode()).decode().strip()
                    self.git("update-index", "--add", "--cacheinfo", f"100644,{new_blob},{rel}", env=env)
                tree = self.git("write-tree", env=env).strip()
            finally:
                shutil.rmtree(idx.parent, ignore_errors=True)
            if tree == self.git("rev-parse", f"{start}^{{tree}}").strip():
                raise StoreError("no change: the new content equals the current content")
            commit = self.git("commit-tree", tree, "-p", start, "-m",
                              f"Propose: {message}" + self._trailers(who), env=self._author_env(who)).strip()
            if self.remote:
                r = subprocess.run(["git", "-C", str(self.path), "push", "-q", "origin",
                                    f"{commit}:refs/heads/{branch}"], capture_output=True, text=True, env=self._env())
                if r.returncode:
                    log.warning("proposal push %s failed: %s", self.name, r.stderr.strip()[-400:])
                    raise self.push_error(r.stderr, f"the proposal branch {branch} was not saved")
            else:
                self.git("update-ref", f"refs/heads/{branch}", commit)
        out = {"proposed": True, "applied": False, "path": rel, "branch": branch, "commit": commit[:12],
               "revision": None if text is None else blob_hash(text.encode())}
        web = self.web_url()
        if self.open_pr:
            try:
                out["pull_request"] = self.open_pr(branch, self.branch, f"Proposal: {message}",
                                                   f"Proposed through workspace-mcp by {who.name} "
                                                   f"(client {who.client}{', run ' + who.run if who.run else ''}).")
            except Exception as e:                       # the branch is pushed; a person can still open the PR
                log.warning("opening a pull request for %s/%s failed: %s", self.name, branch, e)
        if web and not out.get("pull_request"):
            out["open_pull_request"] = f"{web}/compare/{self.branch}...{branch}?expand=1"
        out["note"] = ("Not applied. The change is on branch " + branch + " and takes effect only when a store owner "
                       "merges the pull request. Tell the user, with the link. Later proposals in this run add to "
                       "the same branch; read from the store shows the current page, not the proposal.")
        return out

    def write(self, who: Identity, path: str, text: str | None, expected: str | None, message: str,
              must_not_exist: bool = False, review: str | None = None) -> dict:
        """text=None deletes. expected: the revision the caller read (None only with must_not_exist)."""
        rel = self.rel(path)
        self.require_write(rel)
        with self.lock:
            return self._attempts(lambda: self._write_locked(who, rel, text, expected, message, must_not_exist,
                                                             review))

    def delete(self, who: Identity, path: str, expected: str, message: str, remove_others: bool = False) -> dict:
        """Delete a page; refused if it holds lines other authors appended in the last few minutes (unless
        remove_others)."""
        rel = self.rel(path)
        self.require_write(rel)
        with self.lock:
            def write():
                if not remove_others:
                    page, current = self.read_raw(rel)
                    theirs = self.others_fresh_appends_removed(rel, who, page, "") if current == expected else []
                    if theirs:
                        raise StoreError(f"{rel} holds lines other agents just appended: {'; '.join(theirs[:5])}. "
                                         f"Deleting the page removes them; never remove other agents' lines. A "
                                         f"person deleting it on purpose can send the same delete with "
                                         f"remove_others=true.")
                return self._write_locked(who, rel, None, expected, message)
            return self._attempts(write)

    def create_many(self, who: Identity, files: list[dict], review: str | None = None) -> dict:
        """Create many pages as one commit and one push (an import). A page that can't be created (bad or
        protected path, already there, looks like a secret, named twice) is listed in `refused` with the reason;
        the rest are created. Nothing is created if none can be."""
        self.require_write()
        with self.lock:
            return self._attempts(lambda: self._create_many_locked(who, files, review))

    def _create_many_locked(self, who: Identity, files: list[dict], review: str | None) -> dict:
        created, refused, seen = [], [], set()
        m = self.manifest()
        for f in files:
            path, content = str(f.get("path") or ""), f.get("content")
            try:
                rel = self.rel(path)
                if self.is_protected(rel, m):
                    raise StoreError(f"{rel} is protected: propose it with a single create and propose=true")
                if rel in seen:
                    raise StoreError("named twice in this call")
                if (self.path / rel).exists():
                    raise StoreError(f"{rel} already exists; read it and use edit")
                if not isinstance(content, str):
                    raise StoreError("content is missing")
                content = content if content.endswith("\n") else content + "\n"
                self._scan(content, "")
            except StoreError as e:
                refused.append({"path": path, "error": str(e)})
                continue
            seen.add(rel)
            created.append((rel, content))
        if not created:
            raise StoreError("nothing created: " + "; ".join(f"{r['path']}: {r['error']}" for r in refused[:5]))
        try:
            for rel, content in created:
                (self.path / rel).parent.mkdir(parents=True, exist_ok=True)
                (self.path / rel).write_bytes(content.encode())
            self.git("add", "--", *[rel for rel, _ in created])
            note = self.review_note(review)
            commit = self._commit(who, f"Create {len(created)} pages",
                                  f"\nReview-Requested: {note}" if note else "")
        except StoreError:
            self.git("reset", "-q", "--hard", f"origin/{self.branch}" if self.remote else "HEAD", check=False)
            self.git("clean", "-q", "-fd", "--", *[rel for rel, _ in created], check=False)
            raise
        return {"commit": commit[:12], "created": [{"path": rel, "revision": blob_hash(c.encode())}
                                                   for rel, c in created],
                "refused": refused, **self.commit_url(commit)}

    # ---- review requests ---------------------------------------------------------------------
    def reviews(self, depth: int = 1000) -> list[dict]:
        """Open review requests, newest first. A write with review="..." records a Review-Requested: trailer; the
        request covers the whole run (or that one commit, without a run) and stays open until a commit with
        Reviewed: <key> (cli reviews --done) closes it."""
        fmt = ("%H%x1f%P%x1f%an%x1f%aI%x1f%(trailers:key=Run,valueonly,separator=%x2c)%x1f"
               "%(trailers:key=Review-Requested,valueonly,separator=%x1d)%x1f"
               "%(trailers:key=Reviewed,valueonly,separator=%x1d)%x1e")
        done, groups, order = set(), {}, []
        for rec in self.git("log", f"--format={fmt}", "-n", str(depth)).split("\x1e"):
            parts = rec.strip("\n").split("\x1f")
            if len(parts) < 7:
                continue
            c, parents, an, at, run, asked, closed = (x.strip() for x in parts[:7])
            done.update(k.strip() for k in closed.split("\x1d") if k.strip())
            key = run or c[:12]
            g = groups.get(key)
            if g is None:
                if not run and not asked:
                    continue
                g = groups[key] = {"key": key, "run": run or None, "who": an, "commits": [], "notes": [],
                                   "requested": None, "last": c, "first": c, "base": parents.split(" ")[0]}
                order.append(key)
            g["commits"].append(c[:12])
            g["first"], g["base"] = c, parents.split(" ")[0]
            for n in (x.strip() for x in asked.split("\x1d") if x.strip()):
                g["notes"].insert(0, n)
                g["requested"] = at
        web, out = self.web_url(), []
        for key in order:
            g = groups[key]
            if not g["notes"] or key in done:
                continue
            files = sorted({f for f in self.git("show", "--name-only", "--format=", *g["commits"]).split("\n")
                            if f.endswith(".md")})
            pages = [{"path": f, **({"url_latest": self.links(f, g["last"])["url_latest"]} if web else {})}
                     for f in files if (self.path / f).is_file()]
            r = {"key": key, "run": g["run"], "who": g["who"], "requested": g["requested"], "notes": g["notes"],
                 "commits": g["commits"], "pages": pages}
            if web and g["base"]:
                r["compare"] = f"{web}/compare/{g['base'][:12]}...{g['last'][:12]}"
            out.append(r)
        return out

    def review_done(self, who: Identity, key: str) -> dict:
        """Close a review request: an empty commit with a Reviewed: trailer records who and when."""
        self.require_write()
        with self.lock:
            return self._attempts(lambda: self._review_done_locked(who, key), fetch_first=True)

    def _review_done_locked(self, who: Identity, key: str) -> dict:
        if key not in {r["key"] for r in self.reviews()}:
            raise StoreError(f"no open review request {key!r}; `reviews` lists them by key (the run ID, or the "
                             f"commit without one)")
        commit = self._commit(replace(who, run=""), f"Review done: {key}", f"\nReviewed: {key}",
                              allow_empty=True)
        return {"key": key, "commit": commit[:12], "reviewed_by": who.name}

    def proposals(self) -> list[dict]:
        """Open proposal branches (propose/*) not yet merged, with the link that shows or opens their pull
        request."""
        if self.remote:
            self.git("fetch", "-q", "--prune", "origin", "+refs/heads/propose/*:refs/remotes/origin/propose/*",
                     remote=True, check=False)
            pattern, strip = "refs/remotes/origin/propose/", "refs/remotes/origin/"
        else:
            pattern, strip = "refs/heads/propose/", "refs/heads/"
        web, out = self.web_url(), []
        for line in self.git("for-each-ref", "--format=%(refname)%09%(objectname)%09%(authorname)%09"
                             "%(authordate:iso-strict)", pattern).split("\n"):
            if not line.strip():
                continue
            ref, sha, an, at = line.split("\t")
            if not subprocess.run(["git", "-C", str(self.path), "merge-base", "--is-ancestor", sha, "HEAD"],
                                  capture_output=True).returncode:
                continue                                  # merged (fast-forward or merge commit)
            branch = ref[len(strip):]
            out.append({"branch": branch, "who": an, "updated": at,
                        **({"pull_request": f"{web}/compare/{self.branch}...{branch}?expand=1"} if web else {})})
        return out

    def edit(self, who: Identity, path: str, edits: list[dict], revision: str, review: str | None = None,
             remove_others: bool = False) -> dict:
        """Apply every replacement in order, each to the text as the previous one left it, as one commit. Each
        is {old, new, heading?, lines?}. If any fails, nothing is saved."""
        rel = self.rel(path)
        self.require_write(rel)
        if not edits:
            raise StoreError("no edits: give old and new, or edits=[{old, new}, ...]")
        with self.lock:
            return self._attempts(lambda: self._edit_locked(who, rel, edits, revision, review, remove_others))

    def _edit_locked(self, who: Identity, rel: str, edits: list[dict], revision: str, review: str | None,
                     remove_others: bool = False) -> dict:
        """If others changed the page since `revision`, the edits are applied to the page as the caller read it
        and merged with the current page (git merge-file): refused only when the changes overlap or touch."""
        text, current = self.read_raw(rel)
        merged = False
        if current == revision or self.own_run_since(rel, revision, who):
            text = apply_edits(text, edits)
        else:
            base = self.past_version(rel, revision)
            if base is None:                             # Stale: a pull may bring it (read on another instance)
                if not re.fullmatch(r"[0-9a-f]{40}", revision or ""):
                    raise StoreError(f"{revision!r} is not a revision: give the 40-character revision read returned, "
                                f"copied exactly, or read {rel} again")
                raise Stale(f"{revision[:12]}… is not a revision of {rel} (in its last 500 changes): check it was "
                            f"copied exactly from a read of this page, or read it again and redo the edit")
            try:
                mine = apply_edits(base.decode("utf-8"), edits)
            except StoreError as e:
                raise Stale(f"your old text isn't in the version you named ({revision[:12]}…): "
                            f"{str(e).split('. ')[0].rstrip('.')}. Quote it from "
                            f"that read, or read {rel} again and redo the edit with the revision it returns") from None
            out = merge_text(text.encode(), base, mine.encode())
            if out is None:
                hunks = conflict_hunks(text.encode(), base, mine.encode())
                add_add = bool(hunks) and all(not any(x.strip() for x in b) for _, b, _ in hunks)
                theirs = [x for c, _, _ in hunks for x in c if x.strip()]   # what others added at that place
                raise self.stale_error(rel, revision, overlap=True, added=theirs if add_add and theirs else None)
            if out.decode("utf-8") == text:              # others already made this change
                by = self.changed_by(rel, revision)
                did = "removed" if all(not e.get("new") for e in edits) else "made this change"
                return {"path": rel, "revision": current, "commit": None,
                        "unchanged": f"already {did}" + (f" (by {', '.join(by[:3])})" if by else "")
                                     + "; nothing to do"}
            text, merged = out.decode("utf-8"), True
        if not remove_others:
            theirs = self.others_fresh_appends_removed(rel, who, self.read_raw(rel)[0], text)
            if theirs:
                raise StoreError(f"your edit deletes lines other agents just appended: {'; '.join(theirs[:5])}. If "
                                 f"one is a duplicate, its author removes it (the earliest copy stays); never remove "
                                 f"other agents' lines. A person tidying up on purpose can send the same edit with "
                                 f"remove_others=true.")
        r = self._write_locked(who, rel, text, current, f"Edit {rel}", review=review)
        if merged:
            r["merged"] = ("others changed this page since your revision, in other places: your edit was applied "
                           "on top of their changes. Read the page again before relying on the rest of it.")
        return r

    def is_log(self, rel: str, page: str) -> bool:
        """A page whose lines are entries, each its own event: frontmatter `type: log`, a `*-log.md` page, or a
        page store.yaml `logs` names (globs). Decided by the page, never by how a line looks: a dated index row
        is not a log entry."""
        if str(parse_frontmatter(page).get("type", "")).strip().lower() == "log" or rel.endswith("-log.md"):
            return True
        logs = self.manifest().get("logs")
        return any(fnmatch.fnmatch(rel, str(g)) for g in (logs if isinstance(logs, list) else []))

    FRESH_APPEND_SECONDS = 600

    def others_fresh_appends_removed(self, rel: str, who: Identity, before: str, after: str) -> list[str]:
        """Lines that going from `before` (the page at HEAD) to `after` removes (deletes, merges into fewer
        lines, or replaces with another line; changing one in place is fine: changed_in_place) and that another author
        appended in the last FRESH_APPEND_SECONDS, as 'line (by X, N s ago)'. Such a line's author removes it
        if it's a duplicate (keep the earliest copy); an agent tidying others' fresh lines races them."""
        b, a = before.split("\n"), after.split("\n")
        deleted = []
        for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, b, a).get_opcodes():
            if op == "delete":
                deleted += [i + 1 for i in range(i1, i2) if b[i].strip()]
            elif op == "replace":                        # merged into fewer lines, or replaced by something else
                shrink = i2 - i1 > j2 - j1
                deleted += [i + 1 for i in range(i1, i2) if b[i].strip() and (
                    shrink or not any(changed_in_place(b[i], x) for x in a[j1:j2]))]
        if not deleted:
            return []
        now = int(time.time())
        cutoff = self.git("rev-list", "-1", f"--before={now - self.FRESH_APPEND_SECONDS}", "HEAD",
                          check=False).strip()
        out = self.git("blame", "--porcelain", f"{cutoff}..HEAD" if cutoff else "HEAD", "--", rel, check=False)
        meta: dict[str, dict] = {}
        line_of: dict[int, str] = {}
        cur = None
        for line in out.splitlines():
            h = BLAME_HEADER.fullmatch(line)
            if h:
                cur = h[1]
                line_of[int(h[3])] = cur
                meta.setdefault(cur, {})
            elif cur and not line.startswith("\t") and " " in line:
                k, _, v = line.partition(" ")
                if k in ("author", "author-time", "summary"):
                    meta[cur][k] = v
        hits = []
        for n in deleted:
            m = meta.get(line_of.get(n, ""), {})
            age = now - int(m.get("author-time", 0))
            if re.fullmatch(rf"Append to {re.escape(rel)}( \(.*\))?", m.get("summary", "")) \
                    and m.get("author") != who.name and age < self.FRESH_APPEND_SECONDS:
                hits.append(f"{b[n - 1].strip()!r} (by {m['author']}, {age} s ago)")
        return hits

    def append(self, who: Identity, path: str, text: str, heading: str | None = None,
               review: str | None = None, revision: str | None = None) -> dict:
        """Add lines at the end of the page, or of the section under `heading` (after its sub-sections). Needs
        no revision and no read, and never conflicts: it goes onto the page as it is when the write runs. Without
        a revision, the result lists `similar`: lines already in that section that share an identifier or most
        words with the new ones (a caller that didn't read can't know them). Given the revision the caller read,
        it lists `added_since` instead: lines others added in between, and `similar` among those."""
        rel = self.rel(path)
        self.require_write(rel)
        if not (text or "").strip():
            raise StoreError("append is empty: give the lines to add")
        with self.lock:
            def write():
                page, current = self.read_raw(rel)
                since = self.added_since(rel, page, current, revision, heading, who) if revision else None
                before = None if revision else section_lines(page, heading)
                out, first, added = append_at(page, text, heading)
                r = self._write_locked(who, rel, out, current,
                                       f"Append to {rel}" + (f" ({heading})" if heading else ""), review=review)
                r["append_id"] = f"{r['commit']}:{first}-{first + len(added) - 1}"
                if before is not None and not self.is_log(rel, page):
                    sim = similar_lines([x for x in added if x.strip()], [x for x in before if x.strip()])
                    if sim:
                        where = "section" if heading else "page"
                        r["similar"] = sim[-self.ADDED_SINCE_MAX:]
                        r["remove_mine_if_duplicate"] = r["append_id"]
                        r["check"] = (f"`similar` lists lines already in this {where} that share an identifier or "
                                      f"most words with yours. Keep the earliest copy: only if one of them says what "
                                      f"your line says, remove yours with edit path='{rel}' "
                                      f"unappend='{r['append_id']}'. Never remove other agents' lines. Otherwise do "
                                      f"nothing.")
                if since is not None:
                    r.update(since)
                    mine = [x for x in added if x.strip()]
                    log = self.is_log(rel, page)
                    if since.get("added_since") and log:
                        r["check"] = ("this is a log: each line is its own entry, never a duplicate of another, "
                                      "even when it names the same item. Never remove yours. Do nothing.")
                    elif since.get("added_since"):
                        where = "section" if heading else "page"
                        sim = similar_lines(mine, since["added_since"])
                        r["similar"] = sim
                        if sim:
                            r["remove_mine_if_duplicate"] = r["append_id"]
                        r["check"] = (
                            (f"the lines in added_since were added to this {where} before yours (after your "
                             f"revision); `similar` lists those that share an identifier or most words with yours. "
                             if sim else
                             f"the lines in added_since were added to this {where} before yours (after your "
                             f"revision); none shares an identifier or most words with yours, so do nothing unless "
                             f"one clearly says the same. ")
                            + f"Keep the earliest copy: only if one of them says what your line says, remove yours "
                              f"with edit path='{rel}' unappend='{r['append_id']}' (no revision needed). Never "
                              f"remove other agents' lines, and never remove yours because of a line added after "
                              f"it: its author removes theirs. Otherwise do nothing.")
                return r
            return self._attempts(write)

    def unappend(self, who: Identity, path: str | None, append_id: str, review: str | None = None,
                 remove_others: bool = False) -> dict:
        """Remove the lines the caller's own append added, wherever they now sit (git blame follows them), with
        no revision: others' changes around them don't conflict. Already gone: nothing to do; changed by
        someone: refused. Without `path`, the page is the one the append went to (an append touches one page).
        Refused on a log page, and when the lines are the earliest copy of a duplicate (every similar line on the
        page came after them): the later copies' authors remove theirs. remove_others=true: a person tidying up."""
        m = re.fullmatch(r"\s*([0-9a-f]{7,40}):(\d+)-(\d+)\s*", append_id or "")
        if not m or not 1 <= int(m[2]) <= int(m[3]):
            raise StoreError("unappend takes the append_id an append returned, like 'a1b2c3d4e5f6:12-13'")
        first, last = int(m[2]), int(m[3])
        commit = self._full(m[1])
        subject, author = self.git("log", "-1", "--format=%s%x1f%an", commit).strip().split("\x1f")
        page_of = re.fullmatch(r"Append to (.+?\.md)(?: \(.*\))?", subject)
        if not page_of:
            raise StoreError(f"{m[1]} is not an append: give the append_id an append returned")
        rel = self.rel(path or page_of[1])
        self.require_write(rel)
        if author != who.name:
            raise StoreError(f"those lines were appended by {author}, not you; unappend removes only your own "
                             f"appends. Never remove other agents' lines.")
        with self.lock:
            def write():
                added = self._appended(rel, commit)
                content = [o for o in range(first, last + 1) if added.get(o, "").strip()]
                if not content or any(o not in added for o in range(first, last + 1)):
                    raise StoreError(f"{m[1]}:{first}-{last} is not lines an append added to {rel}: give the "
                                     f"append_id that append returned for this page")
                page, current = self.read_raw(rel)
                rows = page.split("\n")
                now = self._lines_now(rel, commit)
                if any(o in now for o in content):       # a blank line it added goes only with its text
                    drop = [n for o, n in now.items() if first <= o <= last]
                    kept = sum(o in now for o in content)
                else:
                    try:
                        drop = self._stand_ins(rel, commit, [added[o] for o in content], rows)
                    except Unchanged as u:
                        return {"path": rel, "revision": current, "commit": None, "removed": 0, "unchanged": str(u)}
                    kept = len(drop)
                gone = set(drop)
                if not remove_others:
                    self._keep_earliest(rel, commit, page, rows, gone)
                rows = [r for i, r in enumerate(rows, 1) if i not in gone]
                r = self._write_locked(who, rel, "\n".join(rows), current,
                                       f"Remove lines appended in {commit[:12]} from {rel}", review=review)
                r["removed"] = len(drop)
                if kept < len(content):
                    r["note"] = (f"{len(content) - kept} of the appended lines were already removed or changed by "
                                 f"others and were left as they are")
                return r
            return self._attempts(write)

    def _keep_earliest(self, rel: str, commit: str, page: str, rows: list[str], gone: set[int]) -> None:
        """Refuse removing an append that is a log entry, or the earliest copy of a duplicate: each similar line
        on the page was added after it (its commit isn't an ancestor of the append's). Without that, the first
        filer, seeing a later copy, removed its line while the later filer removed theirs, and neither was left."""
        if self.is_log(rel, page):
            raise StoreError(f"{rel} is a log: each line is its own entry, never a duplicate of another, so don't "
                             f"remove yours. A person tidying up can send the same unappend with remove_others=true.")
        mine = [rows[n - 1] for n in sorted(gone) if rows[n - 1].strip()]
        others = {i: x for i, x in enumerate(rows, 1) if i not in gone and x.strip()}
        alike = set(similar_lines(mine, list(others.values())))
        at = [i for i, x in others.items() if x in alike]
        if not at:
            return                                       # no duplicate: removing it is the author's call
        blame, by_line = self.git("blame", "--porcelain", "HEAD", "--", rel, check=False), {}
        for h in map(BLAME_HEADER.fullmatch, blame.splitlines()):
            if h:
                by_line[int(h[3])] = h[1]
        ancestor = lambda c: subprocess.run(["git", "-C", str(self.path), "merge-base", "--is-ancestor", c, commit],
                                            capture_output=True).returncode == 0
        if not any(c and c != commit and ancestor(c) for c in {by_line.get(i) for i in at}):
            later = [others[i] for i in at][:3]
            raise StoreError(f"your line is the earliest copy: {'; '.join(map(repr, later))} came after it. Keep "
                             f"the earliest copy: their authors remove theirs, so leave yours. A person tidying up "
                             f"can send the same unappend with remove_others=true.")

    def _appended(self, rel: str, commit: str) -> dict[int, str]:
        """{line number in `commit`'s version: text} of the lines `commit`, an append to `rel`, added."""
        subject = self.git("log", "-1", "--format=%s", commit).strip()
        if not re.fullmatch(rf"Append to {re.escape(rel)}( \(.*\))?", subject):
            return {}
        parent = self.git("rev-parse", "-q", "--verify", f"{commit}~1", check=False).strip()
        out = self.git("blame", "--porcelain", f"{parent}..{commit}" if parent else commit, "--", rel, check=False)
        added, at = {}, None
        for line in out.splitlines():
            h = BLAME_HEADER.fullmatch(line)
            if h:
                at = int(h[2]) if h[1] == commit else None
            elif line.startswith("\t") and at is not None:
                added[at] = line[1:].rstrip("\r")
        return added

    def _lines_now(self, rel: str, commit: str) -> dict[int, int]:
        """{line number in `commit`'s version: current line number} of its lines still there unchanged."""
        parent = self.git("rev-parse", "-q", "--verify", f"{commit}~1", check=False).strip()
        out = self.git("blame", "--porcelain", f"{parent}..HEAD" if parent else "HEAD", "--", rel, check=False)
        return {int(h[2]): int(h[3]) for h in map(BLAME_HEADER.fullmatch, out.splitlines()) if h and h[1] == commit}

    def _stand_ins(self, rel: str, commit: str, texts: list[str], rows: list[str], hops: int = 8) -> list[int]:
        """The appended lines are gone by blame. Git can't tell identical lines apart: when another append's
        unappend removed one of several identical lines, the diff may record a different copy as removed, so
        that unappend's own line stands in for this one. Follow such unappends and return the stand-ins'
        current line numbers; if the lines were really removed, say so; if changed, refuse."""
        cur, first = commit, None
        for _ in range(hops):
            added = self._appended(rel, cur)
            line = next((o for o, t in sorted(added.items()) if t.strip()), None)
            if line is None:
                break
            rev = self.git("blame", "--reverse", "--porcelain", "-L", f"{line},{line}", f"{cur}..HEAD", "--", rel,
                           check=False)
            h = next(filter(None, map(BLAME_HEADER.fullmatch, rev.splitlines())), None)
            later = self.git("rev-list", "--reverse", "--ancestry-path", f"{h[1]}..HEAD", "--", rel,
                             check=False).split() if h else []
            if not later:
                break
            gone_in, at = later[0], int(h[2])
            author = self.git("log", "-1", "--format=%an", gone_in).strip()
            for d in map(re.compile(r"@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@").match,
                         self.git("diff", "-U0", h[1], gone_in, "--", rel, check=False).splitlines()):
                if d and int(d[1]) <= at < int(d[1]) + int(d[2] or 1) and int(d[3] or 1) > 0:
                    raise StoreError(f"your appended line was changed by {author} (commit {gone_in[:12]}), so it "
                                     f"wasn't removed. Read {rel}; if it should still go, edit it.")
            first = first or (author, gone_in)
            s = re.fullmatch(r"Remove lines appended in ([0-9a-f]{12}) from .*",
                             self.git("log", "-1", "--format=%s", gone_in).strip())
            other = self._full(s[1]) if s else None
            if not other or other == cur:                # removed for real (by its own unappend, or an edit)
                break
            now = self._lines_now(rel, other)
            want = collections.Counter(texts)
            stand = []
            for n in sorted(now.values()):
                t = rows[n - 1].rstrip("\r")
                if want[t] > 0:
                    want[t] -= 1
                    stand.append(n)
            if stand:
                return stand
            cur = other
        if first:
            raise Unchanged(f"already removed by {first[0]} (commit {first[1][:12]}); nothing to do")
        raise StoreError(f"the lines {commit[:12]} appended to {rel} can't be found; read the page")

    ADDED_SINCE_MAX = 20

    def added_since(self, rel: str, page: str, current: str, revision: str, heading: str | None,
                    who: Identity) -> dict:
        """Non-blank lines in the page's (or section's) current text that weren't in it at `revision` (counted:
        a line there twice now and once then is listed once; a line that only moved is not)."""
        if revision == current or self.own_run_since(rel, revision, who):
            return {"added_since": []}
        base = self.past_version(rel, revision)
        if base is None:
            return {"added_since_unknown": "that revision isn't a recent version of this page, so what others added "
                                           "since can't be listed. Read the page if your line might repeat one."}

        def part(text: str) -> list[str] | None:
            rows = text.replace("\r\n", "\n").split("\n")
            if not heading:
                return rows
            try:
                lo, hi = section_span(text, heading)
            except StoreError:
                return None
            return rows[lo:hi]                           # the section's body, without its heading line
        old, now = part(base.decode("utf-8", "replace")), part(page)
        if now is None:
            return {"added_since": []}
        added = lines_added(old or [], now)
        r: dict = {"added_since": added[-self.ADDED_SINCE_MAX:]}        # the latest: nearest to your line
        if len(added) > self.ADDED_SINCE_MAX:
            r["added_since_more"] = len(added) - self.ADDED_SINCE_MAX
        return r

    def history(self, path: str | None = None, author: str | None = None, session: str | None = None,
                limit: int = 20, run: str | None = None, exact_run: bool = False) -> list[dict]:
        """run: a run ID matches exactly; a bare label also matches every run ID issued from it (label~...)."""
        fmt = "%H%x1f%an%x1f%aI%x1f%s%x1f%(trailers:key=Client,valueonly,separator=%x2c)%x1f" \
              "%(trailers:key=Session,valueonly,separator=%x2c)%x1f%(trailers:key=Run,valueonly,separator=%x2c)%x1e"
        args = ["log", f"--format={fmt}", "-n", "2000"] + (["--", self.rel(path)]
                                                          if path else [])
        out = []
        for rec in self.git(*args).split("\x1e"):
            parts = rec.strip("\n").split("\x1f")
            if len(parts) < 7:
                continue
            c, an, at, subj, client, sess, rn = (p.strip() for p in parts[:7])
            run_hit = not run or rn == run or (not exact_run and "~" not in run and rn.startswith(run + "~"))
            if (author and an != author) or (session and sess != session) or not run_hit:
                continue
            out.append({"commit": c[:12], "author": an, "time": at, "summary": subj, "client": client,
                        "session": sess, "run": rn, **self.commit_url(c)})
            if len(out) >= limit:
                break
        return out

    def _full(self, ref: str) -> str:
        full = self.git("rev-parse", "--verify", "-q", f"{ref}^{{commit}}", check=False).strip()
        if not full:
            raise StoreError(f"no commit {ref!r}")
        return full

    def revert(self, who: Identity, commit: str | None = None, session: str | None = None,
               since: str | None = None, commits: list[str] | None = None, run: str | None = None) -> dict:
        """Undo, as one new commit, exactly one of: a commit; a list of commits (e.g. the ones your writes returned);
        every commit labelled with a run; every commit of an MCP session (2025-era clients); or a commit and every
        later one by the same author and client (since). All or nothing: a conflict changes nothing."""
        self.require_write()
        if sum(map(bool, (commit, session, since, commits, run))) != 1:
            raise StoreError("give exactly one of commit, commits, run, since or session")
        with self.lock:
            return self._attempts(lambda: self._revert_locked(who, commit, session, since, commits, run),
                                  fetch_first=True)

    def _revert_locked(self, who, commit, session, since, commits, run) -> dict:
        if commit:
            targets, what = [self._full(commit)], f"commit {commit}"
        elif commits:
            wanted = {self._full(c) for c in commits}
            # Newest first, so each revert applies on top of the next-older one.
            order = self.git("rev-list", "HEAD").split()
            missing = wanted - set(order)
            if missing:
                raise StoreError(f"not on main: {', '.join(m[:12] for m in missing)}")
            targets = [h for h in order if h in wanted]
            what = f"{len(targets)} commits"
        elif since:
            full = self._full(since)
            if subprocess.run(["git", "-C", str(self.path), "merge-base", "--is-ancestor", full, "HEAD"],
                              capture_output=True).returncode:
                raise StoreError(f"commit {since!r} is not on main")
            key = self.git("log", "-1", "--format=%an%x1f%(trailers:key=Client,valueonly)", full).strip()
            later = self.git("log", "--format=%H%x1f%an%x1f%(trailers:key=Client,valueonly)%x1e",
                             f"{full}..HEAD").split("\x1e")
            targets = [h for h, an, cl in (r.strip("\n").split("\x1f")[:3] for r in later if r.strip())
                       if f"{an}\x1f{cl.strip()}" == key] + [full]
            what = f"since {since} ({len(targets)} commits)"
        else:
            if run and "~" not in run:
                ids = sorted({h["run"] for h in self.history(run=run, limit=500)})
                raise StoreError(f"give the run ID, not the label: {', '.join(ids) or 'none found'}")
            hist = self.history(session=session, run=run, limit=500, exact_run=True)
            targets = [self.git("rev-parse", h["commit"]).strip() for h in hist]
            label = f"run {run}" if run else f"session {session}"
            if not targets:
                raise StoreError(f"no commits from {label}")
            what = f"{label} ({len(targets)} commits)"
        r = subprocess.run(["git", "-C", str(self.path), "revert", "--no-commit", *targets],
                           capture_output=True, text=True)
        if r.returncode:
            self.git("revert", "--abort", check=False)
            self.git("reset", "-q", "--hard", "HEAD")
            raise StoreError("revert conflicts with later edits; nothing was changed. Revert the later commits "
                             "first, or edit by hand")
        touched = [x for x in self.git("diff", "--cached", "--name-only").split("\n") if x]
        m = self.manifest()
        blocked = [x for x in touched if self.is_protected(x, m) or not x.endswith(".md")]
        if blocked:
            self.git("reset", "-q", "--hard", "HEAD")
            raise StoreError(f"store {self.name}: the revert would change protected files "
                             f"({', '.join(blocked)}); those change only by a reviewed pull request")
        new = self._commit(replace(who, run=""), f"Revert {what}")  # unlabelled: a revert is not part of the run
        return {"commit": new[:12], "reverted": [t[:12] for t in targets], **self.commit_url(new)}


def apply_edit(text: str, old: str | None, new: str | None, heading: str | None = None,
               lines: str | None = None) -> str:
    if not old:
        raise StoreError("old text is empty; quote the exact text to replace")
    if new is None:
        raise StoreError("new text is missing; give new='' to delete the old text")
    if line_endings(text) == "crlf" and "\r" not in old + new:
        old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")   # quoted from read, which shows LF
    elif line_endings(text) != "crlf" and "\r\n" in old + new:
        old, new = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")   # a Windows client's CRLF text
    rows = text.split("\n")
    lo, hi = scope_span(text, heading, lines)
    before, scope, after = "\n".join(rows[:lo - 1]), "\n".join(rows[lo - 1:hi]), "\n".join(rows[hi:])
    n = scope.count(old)
    where = (f"section {heading!r}" + (f", lines {lo}-{hi}" if lines else "")) if heading else \
        f"lines {lo}-{hi}" if lines else "the file"
    if n != 1:
        raise StoreError(f"old text found {n} times in {where}; it must match exactly once. "
                         + ("Quote more surrounding text, or narrow with heading= or lines=." if n else
                            "Re-read the file and quote it exactly (whitespace included)."))
    scope = scope.replace(old, new, 1)
    parts = ([before] if lo > 1 else []) + [scope] + ([after] if hi < len(rows) else [])
    return "\n".join(parts)


def apply_edits(text: str, edits: list[dict]) -> str:
    """Apply each {old, new, heading?, lines?} in order, each to the text the previous one left."""
    for i, e in enumerate(edits):
        try:
            text = apply_edit(text, e.get("old"), e.get("new"), e.get("heading"), e.get("lines"))
        except StoreError as err:
            raise StoreError((f"edit {i + 1} of {len(edits)}: " if len(edits) > 1 else "") + str(err)
                             + (" Nothing was saved." if len(edits) > 1 else "")) from None
    return text


BLAME_HEADER = re.compile(r"([0-9a-f]{40}) (\d+) (\d+)(?: \d+)?")   # git blame --porcelain: commit orig final
ID_TOKEN = re.compile(r"(?<![\w/.])(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[A-Za-z0-9][\w-]{3,}")   # letters and digits
LINK_TARGET = re.compile(r"\]\(([^)\s]+)\)|(https?://[^\s)>\]|]+)")
WORD = re.compile(r"[a-z0-9]+")
STOPWORDS = frozenset("the and for with from that this are was were not but has have its into per via use one "
                      "all any can our out see new now".split())


def line_ids(line: str) -> set[str]:
    """A line's identifier-like tokens (letters and digits, e.g. ABC0012345, ITEM-2) and link targets."""
    return {t.lower() for t in ID_TOKEN.findall(line)} | {(a or b).rstrip("/").lower()
                                                          for a, b in LINK_TARGET.findall(line)}


def changed_in_place(old: str, new: str) -> bool:
    """Whether `new` is `old` edited rather than replaced by another line: it keeps one of old's identifiers;
    with none to keep, it shares most words or most characters (a table row compared by its cells, since
    every row shares the pipes)."""
    ids = line_ids(old)
    if ids:
        return bool(ids & line_ids(new))
    cells = lambda x: " ".join(c.strip() for c in x.strip().strip("|").split("|")) if x.lstrip().startswith("|") \
        else x.strip()
    return bool(similar_lines([old], [new])) or difflib.SequenceMatcher(None, cells(old), cells(new)).ratio() >= 0.5


def similar_lines(mine: list[str], others: list[str]) -> list[str]:
    """The lines of `others` that may say what a line of `mine` says: they share an identifier-like token
    (letters and digits, e.g. ABC0012345) or a link target, the same words, or most of its words. A hint for
    the agent, which judges; a different wording with none of these is missed."""
    ids = line_ids

    def words(line: str) -> set[str]:
        return {w for w in WORD.findall(line.lower()) if len(w) > 2 and w not in STOPWORDS}
    out = []
    for o in others:
        oi, ow = ids(o), words(o)
        for m in mine:
            mi, mw = ids(m), words(m)
            if mi & oi:
                out.append(o)
                break
            if mi and oi:                                # both name an item, and not the same one
                continue
            if (mw and mw == ow) or (len(mw) >= 2 and len(mw & ow) >= max(2, 0.6 * len(mw))):
                out.append(o)
                break
    return out


def lines_added(old: list[str], new: list[str]) -> list[str]:
    """Non-blank lines of `new` beyond those in `old`, counted (a line there twice now and once then is listed
    once; a line that only moved is not). Linear: a diff is slow on pages of repeated lines."""
    left = Counter(line for line in old if line.strip())
    added = []
    for line in new:
        if not line.strip():
            continue
        if left[line]:
            left[line] -= 1                              # was there: the earliest copies count as the old ones
        else:
            added.append(line)
    return added


def conflict_hunks(current: bytes, base: bytes, mine: bytes) -> list[tuple[list[str], list[str], list[str]]]:
    """The parts a three-way merge can't settle, as (current, base, mine) lines each. Markers carry a random tag
    and an unusual width, so a page line that looks like one is not taken for one."""
    tag, size = secrets.token_hex(6), 41
    with tempfile.TemporaryDirectory(prefix="ws-merge-") as d:
        names = []
        for n, data in (("current", current), ("base", base), ("mine", mine)):
            Path(d, n).write_bytes(data)
            names.append(str(Path(d, n)))
        r = subprocess.run(["git", "merge-file", "-p", "-q", "--diff3", f"--marker-size={size}",
                            "-L", f"c{tag}", "-L", f"b{tag}", "-L", f"m{tag}", *names], capture_output=True)
    marks = {"<" * size + f" c{tag}": 0, "|" * size + f" b{tag}": 1, "=" * size: 2, ">" * size + f" m{tag}": 3}
    hunks, part = [], None
    for line in r.stdout.decode("utf-8", "replace").replace("\r\n", "\n").split("\n"):
        k = marks.get(line)
        if k == 0 and part is None:
            part = ([], [], [])
            at = 0
        elif part is not None and k == at + 1:
            at = k
            if k == 3:
                hunks.append(part)
                part = None
        elif part is not None:
            part[at].append(line)
    return hunks


def merge_text(current: bytes, base: bytes, mine: bytes) -> bytes | None:
    """Three-way merge of a page (git merge-file, bytes both ways): None if the changes overlap or touch,
    including lines both sides added at the same spot (git can't tell two log entries from two contradictory
    updates; `append` is for adding to a log)."""
    with tempfile.TemporaryDirectory(prefix="ws-merge-") as d:
        names = []
        for n, data in (("current", current), ("base", base), ("mine", mine)):
            Path(d, n).write_bytes(data)
            names.append(str(Path(d, n)))
        r = subprocess.run(["git", "merge-file", "-p", "-q", *names], capture_output=True)
    return r.stdout if r.returncode == 0 else None


LIST_ITEM = re.compile(r"\s*([-*+]|\d+[.)])\s")
TABLE_ROW = re.compile(r"\s*\|")


def append_text(text: str, add: str, heading: str | None = None) -> str:
    return append_at(text, add, heading)[0]


def append_at(text: str, add: str, heading: str | None = None) -> tuple[str, int, list[str]]:
    """`add` on the lines after the last non-blank line of the page or of the section under `heading`. Start
    `add` with a blank line to begin a new paragraph of prose; without one it continues a list, table or log.
    A blank line between a list item and another, or a table row and another, is dropped: in a table it would
    end the table, in a list it would space the list out. Only the last non-blank line is looked at, so a list
    that ends in a wrapped continuation line keeps the blank line."""
    nl = "\r" if line_endings(text) == "crlf" else ""
    add = add.replace("\r\n", "\n")
    lines = add.strip("\n").split("\n")
    rows = text.split("\n")
    lo, hi = section_span(text, heading) if heading else (1, len(rows))
    k = hi - 1
    while k >= lo and not rows[k].strip():
        k -= 1
    if not heading and k == 0 and not rows[0].strip():
        k = -1                                           # an empty page
    last = rows[k].rstrip("\r") if k >= 0 else ""
    joins = any(p.match(last) and p.match(lines[0]) for p in (LIST_ITEM, TABLE_ROW))
    if add.startswith("\n") and not joins:
        lines = [""] + lines
    rows[k + 1:k + 1] = [line + nl for line in lines]
    out = "\n".join(rows)
    return (out if out.endswith("\n") else out + nl + "\n"), k + 2, lines   # the first added line, 1-based


# ---- search index -----------------------------------------------------------------------------------------------

SCHEMA_VERSION = "8"            # 8: pg/pgx, each page's words; 7: secx; 6: CRLF frontmatter is parsed


def _date_epoch(value: str, field_name: str) -> int:
    try:
        return int(time.mktime(time.strptime(str(value)[:10], "%Y-%m-%d")))
    except (ValueError, TypeError):
        raise StoreError(f"{field_name} must be a date like 2026-11-30") from None


class Index:
    """SQLite FTS5 over heading sections of every store, plus per-file metadata. Kept on the volume and keyed by
    each store's indexed HEAD, so a restart reindexes only what changed; delete the file to rebuild from git."""

    READERS = 8              # idle read connections kept (more open while more searches run at once)
    MMAP = 1 << 30           # readers map the index file (up to this many bytes): a search ~20% faster

    def __init__(self, path: str = ":memory:", workers: int = 0):
        """workers: search in up to this many processes (started as searches overlap), so searches run at once;
        0 searches in the calling thread. In one process they would queue: SQLite's allocator and Python each
        hold a process-wide lock for part of every search. An in-memory index always searches in-process."""
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._readers_only(path, workers if path != ":memory:" else 0)
        self.db = sqlite3.connect(path, check_same_thread=False)
        with self.mu:
            if path != ":memory:":
                self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
            row = self.db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
            if not row or row[0] != SCHEMA_VERSION:
                self.db.executescript("""DROP TABLE IF EXISTS files; DROP TABLE IF EXISTS sec;
                    DROP TABLE IF EXISTS heads; DROP TABLE IF EXISTS links; DROP TABLE IF EXISTS secx_words;
                    DROP TABLE IF EXISTS secx; DROP TABLE IF EXISTS pgx_words; DROP TABLE IF EXISTS pgx;
                    DROP TABLE IF EXISTS pg;""")
            self.db.executescript("""
              CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY, store TEXT, path TEXT, title TEXT, size INT,
                                               changed INT, revision TEXT, fm TEXT, r0 INT, r1 INT,
                                               UNIQUE(store, path));
              CREATE VIRTUAL TABLE IF NOT EXISTS sec USING fts5(store UNINDEXED, path, heading, body, meta,
                                               start UNINDEXED, end UNINDEXED, pid UNINDEXED,
                                               tokenize='porter unicode61');
              -- each page's words, once per page (rowid = files.id; no text, no positions): pg by Porter stem,
              -- pgx as written, so search can tell 'generated' from 'general' (both 'gener'). Together about
              -- 10% of the index; they answer 'which pages have this word' without visiting sections.
              CREATE VIRTUAL TABLE IF NOT EXISTS pg USING fts5(t, content='', detail=none,
                                               tokenize='porter unicode61');
              CREATE VIRTUAL TABLE IF NOT EXISTS pgx USING fts5(t, content='', detail=none, tokenize='unicode61');
              CREATE VIRTUAL TABLE IF NOT EXISTS pgx_words USING fts5vocab(pgx, 'row');
              CREATE TABLE IF NOT EXISTS heads(store TEXT PRIMARY KEY, head TEXT);
              CREATE TABLE IF NOT EXISTS links(store TEXT, src TEXT, dst TEXT);
              CREATE INDEX IF NOT EXISTS links_dst ON links(store, dst);
              CREATE INDEX IF NOT EXISTS links_src ON links(store, src);""")
            self.db.execute("INSERT OR REPLACE INTO meta VALUES('schema', ?)", (SCHEMA_VERSION,))
            self._scratch(self.db)
            self.db.commit()

    def _readers_only(self, path: str, workers: int = 0) -> Index:
        self.path, self.workers, self.db = path, workers, None
        self.mu = threading.RLock()          # the writer: self.db and every change to the index
        self.idle: list[sqlite3.Connection] = []
        self.idle_mu = threading.Lock()
        self.procs: ProcessPoolExecutor | None = None
        self.procs_mu = threading.Lock()
        self.spans: collections.deque = collections.deque(maxlen=256)   # (pid, start, end) of worker searches
        self.breaks = 0                      # pools broken in a row: after 3, search in-process
        return self

    def _pool(self) -> ProcessPoolExecutor | None:
        if not self.workers:
            return None
        with self.procs_mu:
            if self.procs is None:
                try:
                    self.procs = ProcessPoolExecutor(self.workers, mp_context=multiprocessing.get_context("spawn"))
                except Exception as e:                    # no process support here (semaphores, a limit)
                    self._no_workers(e)
            return self.procs

    def _no_workers(self, e: BaseException) -> None:
        log.warning("searching in-process from now on: search processes failed (%s: %s)", type(e).__name__, e)
        self.workers = 0

    def warm(self) -> None:
        """Start one search process now, so the first search doesn't wait for it. Never fails."""
        try:
            pool = self._pool()
            if pool:
                pool.submit(os.getpid)
        except Exception as e:
            self._no_workers(e)

    @staticmethod
    def _scratch(db: sqlite3.Connection) -> None:
        """search's scratch tables: one connection's own, in memory (the image's root may be read-only)."""
        db.executescript("""PRAGMA temp_store = MEMORY;
          CREATE TEMP TABLE IF NOT EXISTS m(pid INTEGER PRIMARY KEY, b REAL);
          CREATE TEMP TABLE IF NOT EXISTS cov(pid INTEGER PRIMARY KEY, stem INTEGER DEFAULT 0,
                                              wr INTEGER DEFAULT 0);""")

    @contextlib.contextmanager
    def reader(self, timing: dict | None = None):
        """A connection for reads: one of a pool on the WAL file, so searches run at once and alongside the
        writer, each seeing the index as last committed (one snapshot per search). An in-memory index has one
        connection, shared under the lock. timing["wait"]: ms spent getting it."""
        t0 = time.perf_counter()
        if self.path == ":memory:":
            with self.mu:
                if timing is not None:
                    timing["wait"] = round((time.perf_counter() - t0) * 1000, 1)
                try:
                    yield self.db
                finally:
                    self.db.commit()                       # end the transaction the scratch tables opened
            return
        with self.idle_mu:
            db = self.idle.pop() if self.idle else None
        if db is None:
            db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30)
            db.execute(f"PRAGMA mmap_size = {self.MMAP}")
            self._scratch(db)
        if timing is not None:
            timing["wait"] = round((time.perf_counter() - t0) * 1000, 1)
        ok = False
        try:
            db.execute("BEGIN")
            yield db
            ok = True
        finally:
            try:
                db.execute("ROLLBACK")                     # a read: nothing to keep; scratch rows go too
            except sqlite3.Error:
                ok = False
            with self.idle_mu:
                keep = ok and len(self.idle) < self.READERS
                if keep:
                    self.idle.append(db)
            if not keep:
                db.close()

    def _broken(self, pool: ProcessPoolExecutor) -> None:
        """Drop a broken pool (the next search starts a new one); after 3 in a row, search in-process."""
        with self.procs_mu:
            if self.procs is pool:
                self.procs = None
                self.breaks += 1
                if self.workers:
                    log.warning("search processes stopped (%d in a row); starting new ones", self.breaks)
                if self.breaks >= 3:
                    self._no_workers(RuntimeError("search processes keep stopping"))
        pool.shutdown(wait=False, cancel_futures=True)

    def close(self) -> None:
        with self.procs_mu:
            procs, self.procs, self.workers = self.procs, None, 0
        if procs:
            procs.shutdown(wait=True, cancel_futures=True)
        with self.idle_mu:
            idle, self.idle = self.idle, []
        for db in idle:
            db.close()
        if self.db:
            with self.mu:
                self.db.close()

    def index_file(self, store: Store, rel: str, changed: int | None = None, manifest: dict | None = None,
                   fresh: bool = False):
        """fresh: the store's rows were just cleared, so there is nothing to delete first."""
        m = manifest or store.manifest()
        f = store.path / rel
        with self.mu:
            if not fresh:
                old = self.db.execute("SELECT r0, r1 FROM files WHERE store=? AND path=?", (store.name, rel)).fetchone()
                if old and old[0] is not None:    # a file's sections have consecutive rowids: delete by range
                    self._drop_pages("store=? AND path=?", (store.name, rel), "rowid BETWEEN ? AND ?", old)
                self.db.execute("DELETE FROM files WHERE store=? AND path=?", (store.name, rel))
                self.db.execute("DELETE FROM links WHERE store=? AND src=?", (store.name, rel))
            try:
                store.safe(rel)
            except StoreError:
                return                                   # a symlink, or not a .md path: never indexed
            if not f.is_file() or any(fnmatch.fnmatch(rel, g) for g in m["search"].get("exclude") or []):
                return
            data = f.read_bytes()
            text = data.decode("utf-8", "replace")
            fm = parse_frontmatter(text)
            title = str(fm.get("title") or next((s["heading"] for s in sections(text) if s["level"] == 1), rel))
            fields = m["search"].get("meta_fields") or DEFAULT_META_FIELDS
            meta = " ".join(" ".join(map(str, v)) if isinstance(v, list) else str(v)
                            for k, v in fm.items() if k in fields and v is not None)
            pid = self.db.execute("INSERT INTO files(store, path, title, size, changed, revision, fm) "
                                  "VALUES(?,?,?,?,?,?,?)", (store.name, rel, title, len(data), changed or 0,
                                                           blob_hash(data), json.dumps(fm, default=str))).lastrowid
            ids = []
            for s in sections(text):
                ids.append(self.db.execute("INSERT INTO sec VALUES(?,?,?,?,?,?,?,?)", (
                    store.name, rel, s["heading"] or title, s["body"], meta, s["start"], s["end"], pid)).lastrowid)
            self.db.executemany("INSERT INTO links VALUES(?,?,?)", [(store.name, rel, d) for d in page_links(rel, text)])
            if ids:
                self.db.execute("UPDATE files SET r0 = ?, r1 = ? WHERE id = ?", (min(ids), max(ids), pid))
                for t in ("pg", "pgx"):
                    self.db.execute(f"INSERT INTO {t}(rowid, t) SELECT ?, {self.PAGE_WORDS} FROM sec "
                                    f"WHERE rowid BETWEEN ? AND ?", (pid, min(ids), max(ids)))

    @staticmethod
    def _times(store: Store, rev_range: str | None) -> dict[str, int]:
        """Last-change time per .md path over rev_range (the whole history only on a full rebuild)."""
        times = {}
        args = ["log", "--format=%x1e%ct", "--name-only", "--no-renames"] + ([rev_range] if rev_range else []) + \
            ["--", "*.md"]
        for block in store.git(*args).split("\x1e"):
            lines = [l for l in block.strip().split("\n") if l]
            if lines:
                for p in lines[1:]:
                    times.setdefault(p, int(lines[0]))
        return times

    @staticmethod
    def _manifest_at(store: Store, commit: str) -> dict:
        raw = store.git("show", f"{commit}:store.yaml", check=False)
        try:
            return _manifest_defaults(yaml.safe_load(raw) if raw else {})
        except yaml.YAMLError:
            return _manifest_defaults({})

    CHUNK = 250

    def refresh(self, store: Store, full: bool = False, progress: Callable[[int, int], None] | None = None) -> int:
        """Reindex what changed since the indexed HEAD (or everything). Returns the number of files reindexed.
        progress(done, total): a store's first index (it isn't served yet). The work is committed in chunks, so
        searches of the other stores aren't held up for the whole of a large store."""
        if progress:
            return self._refresh_chunked(store, full, progress)
        head = store.head()
        with self.mu:
            row = self.db.execute("SELECT head FROM heads WHERE store=?", (store.name,)).fetchone()
        if row and row[0] == head and not full:
            return 0
        if row and not full and store.git("cat-file", "-t", row[0], check=False).strip() != "commit":
            full = True                       # the indexed HEAD is gone (force-push, fresh clone): rebuild
        m = store.manifest()
        with self.mu:
            known = {}
            if full or not row:
                times = self._times(store, None)
                self._drop_pages("store=?", (store.name,), "store=?", (store.name,))
                self.db.execute("DELETE FROM files WHERE store=?", (store.name,))
                self.db.execute("DELETE FROM links WHERE store=?", (store.name,))
                changed = store.files()
            else:
                times = self._times(store, f"{row[0]}..{head}")
                changed = [p for p in store.git("diff", "--name-only", "--no-renames", row[0], head, "--",
                                                "*.md").split("\n") if p]
                if m["search"] != self._manifest_at(store, row[0])["search"]:
                    changed = sorted(set(changed) | set(store.files()))   # search settings changed: redo all
                    known = dict(self.db.execute("SELECT path, changed FROM files WHERE store=?",
                                                 (store.name,)).fetchall())
            fresh = bool(full or not row)
            for rel in changed:
                self.index_file(store, rel, times.get(rel) or known.get(rel), m, fresh=fresh)
            self.db.execute("INSERT OR REPLACE INTO heads VALUES(?,?)", (store.name, head))
            self.db.commit()
        return len(changed)

    def _refresh_chunked(self, store: Store, full: bool, progress: Callable[[int, int], None]) -> int:
        head = store.head()
        with self.mu:
            row = self.db.execute("SELECT head FROM heads WHERE store=?", (store.name,)).fetchone()
        if row and row[0] == head and not full:
            progress(0, 0)
            return 0
        if not full and row and store.git("cat-file", "-t", row[0], check=False).strip() == "commit":
            return self.refresh(store)                    # a small catch-up: one transaction as usual
        m, times, changed = store.manifest(), self._times(store, None), store.files()
        with self.mu:                                     # no heads row until the end: a crash midway rebuilds
            self._drop_pages("store=?", (store.name,), "store=?", (store.name,))
            for t in ("heads", "files", "links"):
                self.db.execute(f"DELETE FROM {t} WHERE store=?", (store.name,))
            self.db.commit()
        progress(0, len(changed))
        for i in range(0, len(changed), self.CHUNK):
            with self.mu:
                for rel in changed[i:i + self.CHUNK]:
                    self.index_file(store, rel, times.get(rel), m, fresh=True)
                self.db.commit()
            progress(min(i + self.CHUNK, len(changed)), len(changed))
        with self.mu:
            self.db.execute("INSERT OR REPLACE INTO heads VALUES(?,?)", (store.name, head))
            self.db.commit()
        return len(changed)

    # a page's words for pg and pgx: its sections' indexed columns (order doesn't matter: no positions)
    PAGE_WORDS = ("group_concat(coalesce(path, '') || ' ' || coalesce(heading, '') || ' ' || coalesce(body, '') "
                  "|| ' ' || coalesce(meta, ''), ' ')")

    def _drop_pages(self, files_where: str, files_args, sec_where: str, sec_args) -> None:
        """Delete pages' words from pg and pgx, then their sections from sec (before their files rows). pg and pgx
        keep no text, so FTS5 needs each page's words back to remove them: they come from sec, which holds the
        same values. Caller holds self.mu."""
        for t in ("pg", "pgx"):
            self.db.execute(f"INSERT INTO {t}({t}, rowid, t) SELECT 'delete', f.id, (SELECT {self.PAGE_WORDS} FROM "
                            f"sec WHERE sec.rowid BETWEEN f.r0 AND f.r1) FROM files f WHERE {files_where} AND "
                            f"f.r0 IS NOT NULL", files_args)
        self.db.execute(f"DELETE FROM sec WHERE {sec_where}", sec_args)

    def forget(self, keep: set[str]) -> list[str]:
        """Drop every store not in keep (removed from the registry)."""
        with self.mu:
            gone = [r[0] for r in self.db.execute("SELECT store FROM heads").fetchall() if r[0] not in keep]
            for s in gone:
                self._drop_pages("store=?", (s,), "store=?", (s,))
                for t in ("files", "heads", "links"):
                    self.db.execute(f"DELETE FROM {t} WHERE store=?", (s,))
            self.db.commit()
        return gone

    def search(self, query: str, stores: list[str], filters: dict | None = None, limit: int = 10,
               path: str | None = None, changed_after: str | None = None, changed_before: str | None = None,
               demote: dict[str, dict] | None = None, links_to: str | None = None, timing: dict | None = None
               ) -> list[dict]:
        """filters: frontmatter field -> exact value, a list (any of), or {"after": x, "before": y} (string
        order, so ISO dates work). A list-valued field matches if any element does. demote: store -> {paths:
        [globs], where: {field: [values]}}; demoted pages come after every page that isn't. One hit
        per page, with up to five of its other matching sections in `also`. Ranking: see _ranked. timing: a dict
        that gets the milliseconds each phase took (match, coverage, snippet), for the audit log."""
        if not stores:
            return []
        try:
            groups = query_groups(query) if (query or "").strip() else None
        except StoreError:
            groups = None                                 # no searchable words (e.g. one letter)
        q = " OR ".join(dict.fromkeys(t for g in groups for t in g)) if groups else None
        if not q and not (filters or path or links_to or changed_after or changed_before):
            raise StoreError("empty query: give words (two letters or more), or narrow without words: filters "
                             "(e.g. {\"number\": \"S-1042\"}), path, changed_after / changed_before or links_to "
                             "list every page that matches")
        timing = {} if timing is None else timing
        pool = self._pool()
        if pool:
            t0 = time.monotonic()
            try:
                job = pool.submit(_search_in_worker, self.path, (
                    query, stores, filters, limit, path, changed_after, changed_before, demote, links_to))
            except BrokenProcessPool:
                job = None
            except Exception as e:                        # can't start a process: search here from now on
                self._no_workers(e)
                job = None
            try:
                hits, tm, span, busy = job.result() if job else (None, None, None, None)
            except BrokenProcessPool:                     # a worker died (killed, out of memory)
                job = None
            if job is None:
                self._broken(pool)
            else:
                self.breaks = 0
                self.spans.append(span)
                timing.update(tm)
                timing["wait"] = round(max(0.0, time.monotonic() - t0 - busy) * 1000, 1)
                return hits
        with self.reader(timing) as db:
            try:
                return self._search(db, query, groups, q, stores, filters, limit, path, changed_after,
                                    changed_before, demote, links_to, timing)
            except sqlite3.OperationalError as e:
                raise StoreError(f"search failed: {e}")

    def _search(self, db, query, groups, q, stores, filters, limit, path, changed_after, changed_before, demote,
                links_to, timing) -> list[dict]:
        where, args = [f"sec.store IN ({','.join('?' * len(stores))})"], list(stores)
        if links_to:
            target = links_to.strip().lstrip("/")
            row = db.execute("SELECT title, fm FROM files WHERE path=? AND store IN (%s) LIMIT 1"
                             % ",".join("?" * len(stores)), [target, *stores]).fetchone()
            keys = link_keys(target, json.loads(row[1]) if row and row[1] else {}, row[0] if row else "")
            where.append(f"EXISTS (SELECT 1 FROM links l WHERE l.store = sec.store AND l.src = sec.path AND l.dst IN "
                         f"({','.join('?' * len(keys))}))")
            args += keys
        for k, v in (filters or {}).items():
            if not re.fullmatch(r"[A-Za-z0-9_\-]+", k):
                raise StoreError(f"bad filter field {k!r}")
            jp = f"'$.\"{k}\"'"
            if isinstance(v, dict):
                if not v or set(v) - {"after", "before"}:
                    raise StoreError(f"filter {k}: a range takes 'after' and/or 'before', e.g. "
                                     f'{{"after": "2026-11-01"}}')
                for op, sym in (("after", ">"), ("before", "<")):
                    if op in v:
                        where.append(f"CAST(json_extract(files.fm, {jp}) AS TEXT) {sym} ?")
                        args.append(str(v[op]))
            else:
                vals = [str(x) for x in (v if isinstance(v, list) else [v])]
                if not vals:
                    raise StoreError(f"filter {k}: empty list")
                where.append(f"EXISTS (SELECT 1 FROM json_each(files.fm, {jp}) je WHERE CAST(je.value AS TEXT) "
                             f"IN ({','.join('?' * len(vals))}))")
                args += vals
        if path:
            p = path.lstrip("/")
            where.append("sec.path >= ? AND sec.path < ?")
            args += [p, p + "\U0010ffff"]
        if changed_after:
            where.append("files.changed >= ?"); args.append(_date_epoch(changed_after, "changed_after") + 86400)
        if changed_before:
            where.append("files.changed < ?"); args.append(_date_epoch(changed_before, "changed_before"))
        limit = max(1, min(limit, 50))
        if q:
            return self._ranked(db, groups, q, stores, where, args, limit, demote, timing,
                                quoted={x.strip().lower() for x in re.findall(r'"([^"]*)"', query)})
        rows = db.execute(
            f"""SELECT sec.store, sec.path, sec.heading, sec.start, sec.end, files.title, files.revision,
                       substr(sec.body, 1, 160), files.fm, files.changed
                FROM sec JOIN files ON files.id = sec.pid
                WHERE {' AND '.join(where)} ORDER BY files.changed DESC, sec.path, sec.start LIMIT ?""",
            [*args, limit * 10]).fetchall()
        # no words: the pages that match, newest first
        rows = sorted(rows, key=lambda r: self._demoted(demote, r[0], r[1], r[8]))
        out, seen = [], set()
        for r in rows:
            if (r[0], r[1]) in seen:
                continue
            seen.add((r[0], r[1]))
            out.append(self._hit(r[:8], r[9]))
        return out[:limit]

    @staticmethod
    def _demoted(demote: dict | None, store: str, path: str, fm_json: str | None) -> bool:
        d = (demote or {}).get(store) or {}
        if not d:
            return False
        fm = json.loads(fm_json) if fm_json else {}
        return any(fnmatch.fnmatch(path, g) for g in d.get("paths") or []) or any(
            str(fm.get(k)) in [str(x) for x in (v if isinstance(v, list) else [v])]
            for k, v in (d.get("where") or {}).items())

    @staticmethod
    def _hit(r, changed) -> dict:
        return {"store": r[0], "path": r[1], "title": r[5], "heading": r[2], "lines": f"{r[3]}-{r[4]}",
                "snippet": (r[7] or "").replace("\n", " "), "revision": r[6],
                "changed": time.strftime("%Y-%m-%d", time.gmtime(changed)) if changed else None}

    COVERAGE_POWER = 3       # a page's bm25 is scaled by (its share of the query's weight) ** this (an integer)
    STEM_ONLY = 0.5          # the weight a word keeps when a page has it only through its Porter stem
    COMMON = 0.3             # in a large index, a word in more than this share of sections is left out
    LARGE = 2000             # sections: below this every word counts (and costs little)
    BM25 = "bm25(sec, 0, 3.0, 4.0, 1.0, 2.0)"

    def _ranked(self, db, groups, q, stores, where, args, limit, demote, timing, quoted=frozenset()) -> list[dict]:
        """Rank pages by bm25, scaled by how much of the query each contains.

        Coverage is per page, over all its sections: a page whose title names the product and whose body says
        what failed has every word, though no one section does. Each query group (a word, a "phrase", or
        alternatives joined by OR) weighs its idf, so rare words count most and a missing 'the' or 'how' costs
        little; a word the page has only through its Porter stem ('general' for 'generated') keeps STEM_ONLY of
        its weight. A page's score is its best section's bm25 times (its share of the query's weight) **
        COVERAGE_POWER, so a page missing one of two rare words keeps an eighth of its score, and repeating the
        words it has can't lift it over the page that has them all. (Strict all-words-first did worse on real
        agent queries, which often add a word the answer page lacks.) The hit shows the page's section with the
        most of the query.

        Cost: one bm25 pass over the matching sections (kept as each page's best), then per group one lookup in
        pg and one in pgx, which hold each page's words once, so coverage never revisits sections; the scoring
        runs in SQLite, so searches on other connections run alongside it. Only the hits' own sections are read
        again. timing gets ms per phase: match, coverage, snippet."""
        clock = [time.perf_counter()]
        def mark(phase):
            now = time.perf_counter()
            timing[phase] = timing.get(phase, 0) + round((now - clock[0]) * 1000, 1)
            clock[0] = now
        # Words in most sections ('the', 'how', 'error' in a store of error reports) say nothing about which page
        # answers, and each costs a pass over nearly every section: leave them out when the query has others.
        # A word counts as written: 'configured' isn't common because 'configure' is everywhere. The sections
        # that have it as written are estimated from those with its stem, by the pages that have each.
        sections_all = db.execute("SELECT sum(r1 - r0 + 1) FROM files").fetchone()[0] or 1
        def common(g):
            n = 0.0
            for t in g:
                w = t.strip('"')
                if not re.fullmatch(r"\w+", w):
                    return False
                by_stem = db.execute("SELECT count(*) FROM sec WHERE sec MATCH ?", (t,)).fetchone()[0]
                if by_stem > self.COMMON * sections_all:
                    pages_stem = db.execute("SELECT count(*) FROM pg WHERE pg MATCH ?", (t,)).fetchone()[0] or 1
                    pages_written = (db.execute("SELECT doc FROM pgx_words WHERE term = ?",
                                                (w.lower(),)).fetchone() or (0,))[0]
                    by_stem *= min(1.0, pages_written / pages_stem)
                n += by_stem
            return n > self.COMMON * sections_all
        content = [g for g in groups if not (len(g) == 1 and g[0].strip('"').lower() in STOPWORDS - quoted)]
        rare = [g for g in content if not common(g)] if sections_all >= self.LARGE else content
        if rare and len(rare) < len(groups):
            groups, q = rare, " OR ".join(dict.fromkeys(t for g in rare for t in g))
        elif not rare:                                   # only common words: plain bm25, nothing to weigh
            groups = []
        pages = db.execute(f"SELECT count(*) FROM files WHERE store IN ({','.join('?' * len(stores))})",
                           stores).fetchone()[0] or 1
        join_files = "JOIN files ON files.id = sec.pid" if any("files." in w for w in where) else ""
        if len(groups) > 62:                             # one bit per group in a 64-bit integer: words past the
                                                         # 62nd that count are left out
            groups = groups[:62]
            q = " OR ".join(dict.fromkeys(t for g in groups for t in g))
        for t in ("m", "cov"):
            db.execute(f"DELETE FROM {t}")
        # each matching page once, with its best section's bm25
        db.execute(f"""INSERT INTO m(pid, b) SELECT sec.pid, {self.BM25} FROM sec {join_files}
                       WHERE sec MATCH ? AND {' AND '.join(where)}
                       ON CONFLICT(pid) DO UPDATE SET b = min(b, excluded.b)""", [q, *args])
        mark("match")
        # per group, the pages that have it by stem and as written: a bit each in cov (one row per page, no sort)
        for gi, g in enumerate(groups):
            bit, terms = 1 << gi, " OR ".join(g)
            written = [as_written(t.strip('"')) for t in g]
            if not all(re.fullmatch(r"[^\W_]+", t.strip('"')) for t in g):
                # a phrase, or a term FTS5 splits (apps-1): by section, and it matches as written
                db.execute("INSERT INTO cov(pid, stem, wr) SELECT pid, :b, :b FROM sec WHERE sec MATCH :q "
                           "ON CONFLICT(pid) DO UPDATE SET stem = stem | :b, wr = wr | :b", {"b": bit, "q": terms})
                continue
            db.execute("INSERT INTO cov(pid, stem) SELECT rowid, :b FROM pg WHERE pg MATCH :q "
                       "ON CONFLICT(pid) DO UPDATE SET stem = stem | :b", {"b": bit, "q": terms})
            if all(written):
                db.execute("INSERT INTO cov(pid, wr) SELECT rowid, :b FROM pgx WHERE pgx MATCH :q "
                           "ON CONFLICT(pid) DO UPDATE SET wr = wr | :b", {"b": bit, "q": " OR ".join(written)})
            else:                                        # a number or code: as written is as stemmed
                db.execute("UPDATE cov SET wr = wr | :b WHERE stem & :b", {"b": bit})
        has = lambda gi, col="c.stem": f"({col} >> {gi} & 1)"
        df = list(db.execute("SELECT " + ", ".join(f"coalesce(sum({has(gi)}), 0)" for gi in range(len(groups))) +
                             " FROM cov c JOIN m ON m.pid = c.pid").fetchone()) if groups else []
        idf = [math.log(1 + (pages - df[gi] + 0.5) / (df[gi] + 0.5)) for gi in range(len(groups))]
        # a page has a group if it matches by stem (an as-written form alone, in a page that doesn't, isn't the
        # word as searched); it has it as written if it also matches as written
        share = "1.0" if not groups else "(" + " + ".join(
            f"{has(gi)} * (CASE WHEN {has(gi, 'c.wr')} THEN {w!r} ELSE {w * self.STEM_ONLY!r} END)"
            for gi, w in enumerate(idf)) + f") / {sum(idf) or 1.0!r}"
        cube = " * ".join(["x.cv"] * int(self.COVERAGE_POWER))
        sql = f"""SELECT f.id, f.store, f.path, f.fm, f.r0, f.r1, f.title, f.revision, f.changed, x.stem
                  FROM (SELECT m.pid, m.b, ifnull(c.stem, 0) AS stem, ifnull({share}, 0) AS cv
                        FROM m LEFT JOIN cov c ON c.pid = m.pid) x JOIN files f ON f.id = x.pid
                  ORDER BY x.b * {cube}, f.store, f.path LIMIT ?"""
        n = limit                                        # demoted pages come after every page that isn't
        while True:
            rows = db.execute(sql, (n,)).fetchall()
            low = [r for r in rows if demote and self._demoted(demote, r[1], r[2], r[3])]
            top = [r for r in rows if r not in low]
            if len(top) >= limit or len(rows) < n:
                break
            n *= 4
        top = (top + low)[:limit]
        mark("coverage")
        informative = [gi for gi in range(len(groups)) if df[gi] <= pages / 4] or list(range(len(groups)))
        label = lambda gi: " OR ".join(t.strip('"') for t in groups[gi])
        # each hit's matching sections, and which groups each holds: one statement per hit
        picks = []
        for pid, st, path, fm, r0, r1, title, rev, changed, stem in top:
            got = [gi for gi in range(len(groups)) if stem >> gi & 1]
            arms = [f"SELECT -1, rowid, {self.BM25}, heading, start, end FROM sec WHERE sec MATCH ? AND rowid "
                    f"BETWEEN ? AND ?"] + [f"SELECT {gi}, rowid, 0, NULL, NULL, NULL FROM sec WHERE sec MATCH ? AND "
                                           f"rowid BETWEEN ? AND ?" for gi in got]
            secs, count = {}, Counter()
            for gi, rid, b, heading, start, end in db.execute(
                    " UNION ALL ".join(arms), [x for t in [q] + [" OR ".join(groups[gi]) for gi in got]
                                              for x in (t, r0, r1)]):
                if gi < 0:
                    secs[rid] = (b, heading, start, end)
                else:
                    count[rid] += 1
            ranked = sorted(secs, key=lambda rid: (-count[rid], secs[rid][0]))   # most of the query, then bm25
            picks.append((ranked[0], secs, ranked[1:], got))
        snip = "SELECT rowid, snippet(sec, 3, '**', '**', '…', 16) FROM sec WHERE sec MATCH ? AND rowid = ?"
        snips = dict(db.execute(" UNION ALL ".join([snip] * len(picks)),
                                [x for p in picks for x in (q, p[0])]).fetchall()) if picks else {}
        out = []
        for (pid, st, path, fm, r0, r1, title, rev, changed, stem), (best, secs, rest, got) in zip(top, picks):
            _, heading, start, end = secs[best]
            h = self._hit((st, path, heading, start, end, title, rev, snips.get(best)), changed)
            if groups:
                h["matched"] = [label(gi) for gi in got]
            lacking = [label(gi) for gi in informative if gi not in got]
            if lacking:
                h["missing"] = lacking
            also = sorted(sorted(rest, key=lambda rid: secs[rid][0])[:5], key=lambda rid: secs[rid][2])
            if also:
                h["also"] = [{"heading": secs[rid][1], "lines": f"{secs[rid][2]}-{secs[rid][3]}"} for rid in also]
            out.append(h)
        mark("snippet")
        return out

    def listing(self, store: str, prefix: str = "") -> list[dict]:
        p = prefix.lstrip("/")
        with self.reader() as db:
            rows = db.execute("SELECT path, title, size, changed FROM files WHERE store=? AND path >= ? AND "
                                   "path < ? ORDER BY path", (store, p, p + "\U0010ffff")).fetchall()
        return [{"path": r[0], "title": r[1], "size": r[2],
                 "changed": time.strftime("%Y-%m-%d", time.gmtime(r[3])) if r[3] else None} for r in rows]

    def head(self, store: str) -> str | None:
        """The commit the store's index reflects."""
        with self.reader() as db:
            r = db.execute("SELECT head FROM heads WHERE store=?", (store,)).fetchone()
        return r[0] if r else None

    def stats(self, store: str) -> tuple[int, int]:
        with self.reader() as db:
            r = db.execute("SELECT count(*), coalesce(sum(size),0) FROM files WHERE store=?", (store,)).fetchone()
        return r[0], r[1]


_WORKER_INDEX: dict[str, Index] = {}


def _search_in_worker(path: str, args: tuple) -> tuple[list[dict], dict, tuple[int, float, float], float]:
    """Index.search in a search process: its own read connections on the index file (WAL: it sees what the
    service last committed, alongside the writer). Returns the hits, ms per phase, (pid, start, end) as wall-clock
    time (comparable across processes) and the seconds it took."""
    idx = _WORKER_INDEX.get(path) or _WORKER_INDEX.setdefault(path, Index.__new__(Index)._readers_only(path))
    t0, start, timing = time.perf_counter(), time.time(), {}
    hits = idx.search(*args, timing=timing)
    return hits, timing, (os.getpid(), start, time.time()), time.perf_counter() - t0


def scope_span(text: str, heading: str | None, lines: str | None) -> tuple[int, int]:
    """Lines (1-based, inclusive) of the whole file, one section, a range like '40-80', '120-' (to the end) or '-15'
    (the first 15), or a range within a section (heading and lines together: the overlap)."""
    total = len(text.split("\n"))
    lo, hi = section_span(text, heading) if heading else (1, total)
    if not lines:
        return lo, hi
    m = re.fullmatch(r"\s*(\d*)\s*(-\s*(\d*)\s*)?", lines)
    if not m or not (m.group(1) or m.group(3)):
        raise StoreError("lines must look like '40-80', '120-' (to the end), '-15' (the first 15) or '82' (one line)")
    a = max(1, int(m.group(1))) if m.group(1) else 1
    b = int(m.group(3)) if m.group(3) else (total if m.group(2) else a)
    if a > total:
        raise StoreError(f"the file has {total} lines")
    b = min(total, b)
    if b < a:
        raise StoreError(f"empty line range {lines!r}")
    if heading:
        if b < lo or a > hi:
            raise StoreError(f"lines {lines!r} are outside section {heading!r} (lines {lo}-{hi})")
        a, b = max(a, lo), min(b, hi)
    return a, b


def json_size(text: str) -> int:
    """Bytes `text` takes inside a JSON string, as the client receives it (UTF-8, escapes included)."""
    return len(json.dumps(text, ensure_ascii=False).encode()) - 2


def read_view(text: str, revision: str, heading: str | None, lines: str | None, max_chars: int) -> dict:
    """Numbered lines of the whole file, one section, or a line range, capped at max_chars: bytes of the text as
    JSON, which is what a client measures (tabs, quotes and newlines are escaped; non-ASCII is several bytes)."""
    all_lines = text.split("\n")
    total = len(all_lines)
    lo, hi = scope_span(text, heading, lines)
    out, size, last = [], 0, lo - 1
    crlf = line_endings(text)
    for n in range(lo, hi + 1):
        row = f"{n:>5}\t{all_lines[n - 1].removesuffix(chr(13)) if crlf != 'lf' else all_lines[n - 1]}"
        cost = json_size(row) + 2                    # + the escaped newline
        if size + cost > max_chars and out:
            break
        out.append(row)
        size += cost
        last = n
    res = {"revision": revision, "total_lines": total, "total_bytes": len(text.encode()), "lines": f"{lo}-{last}",
           "text": "\n".join(out)}
    if last < hi:
        res["truncated"] = f"stopped at line {last} (size cap); continue with lines='{last + 1}-{hi}'"
    if crlf != "lf":
        res["line_endings"] = crlf + (": shown without the CR; quote text with plain newlines, and edit keeps the "
                                      "page's CRLF" if crlf == "crlf" else ": shown without the CR; edit text that "
                                      "spans lines may not match")
    return res
