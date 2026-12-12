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

import base64, fnmatch, hashlib, logging, json, math, os, re, secrets, shutil, sqlite3, subprocess, tempfile, \
    threading, time, urllib.parse
from collections import Counter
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
    """An FTS5 query (for the unstemmed secx) for a word's inflected forms, which match the word as written,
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
        before = self.head()
        self.git("fetch", "-q", "origin", self.branch, remote=True)
        self.git("reset", "-q", "--hard", f"origin/{self.branch}")   # the service never keeps unpushed work
        return self.head() != before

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
        p = PurePosixPath(path.strip().lstrip("/"))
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
            raise StoreError(f"no file {path!r} in store {self.name}")
        data = f.read_bytes()
        return data.decode("utf-8"), blob_hash(data)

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
        return commit

    def push_error(self, stderr: str, what: str = "nothing was saved") -> StoreError:
        """Record a failed push and say what the agent should do: re-read and redo after a race; otherwise stop,
        because retrying can't help until the operator fixes the service."""
        reason, meaning = push_failure(stderr)
        if reason == "race":
            self.health["push_races"] = self.health.get("push_races", 0) + 1        # another writer won: benign
            return StoreError(f"push refused: {meaning}; {what}. Re-read the file and redo the change.")
        self.health.update(push_failed=time.time(), push_reason=reason, push_error=git_cause(stderr))
        return StoreError(f"the service can't write to store {self.name}: {meaning} ({reason}); {what}. Retrying "
                          f"won't help. Tell the user that the service's operator must fix it (its /status shows "
                          f"the reason).")

    def _blob_at(self, commit: str, rel: str) -> str:
        return self.git("rev-parse", "-q", "--verify", f"{commit}:{rel}", check=False).strip()

    def stale_error(self, rel: str, expected: str) -> StoreError:
        """The current revision is not echoed: the agent must read the file again, so a passing check means it
        saw the current text."""
        who = []
        try:
            for c in self.history(rel, limit=10):
                if self._blob_at(c["commit"], rel) == expected:
                    break
                if c["author"] not in who:
                    who.append(c["author"])
        except StoreError:
            pass
        by = f" (changed by {', '.join(who[:3])})" if who else ""
        return StoreError(f"{rel} changed since you read it{by}. Read it again (the section you are changing is "
                          f"enough) and redo the edit with the revision that read returns.")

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
                raise StoreError(f"no file {rel!r} in store {self.name}")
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
                out["warning"] = (f"page is {size // 1024} KB, over the store's {budget // 1024} KB budget: move "
                                  f"history or logs to {rel[:-3]}-log.md, or split the page")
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
            self.pull()
            return self._write_locked(who, rel, text, expected, message, must_not_exist, review)

    def create_many(self, who: Identity, files: list[dict], review: str | None = None) -> dict:
        """Create many pages as one commit and one push (an import). A page that can't be created (bad or
        protected path, already there, looks like a secret, named twice) is listed in `refused` with the reason;
        the rest are created. Nothing is created if none can be."""
        self.require_write()
        created, refused, seen = [], [], set()
        with self.lock:
            self.pull()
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
            self.pull()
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

    def edit(self, who: Identity, path: str, edits: list[dict], revision: str, review: str | None = None) -> dict:
        """Apply every replacement in order, each to the text as the previous one left it, as one commit. Each
        is {old, new, heading?, lines?}. If any fails, nothing is saved."""
        rel = self.rel(path)
        self.require_write(rel)
        if not edits:
            raise StoreError("no edits: give old and new, or edits=[{old, new}, ...]")
        with self.lock:
            self.pull()
            text, current = self.read_raw(rel)
            if current != revision and not self.own_run_since(rel, revision, who):
                raise self.stale_error(rel, revision)
            for i, e in enumerate(edits):
                try:
                    text = apply_edit(text, e.get("old"), e.get("new"), e.get("heading"), e.get("lines"))
                except StoreError as err:
                    raise StoreError((f"edit {i + 1} of {len(edits)}: " if len(edits) > 1 else "") + str(err)
                                     + (" Nothing was saved." if len(edits) > 1 else "")) from None
            return self._write_locked(who, rel, text, current, f"Edit {rel}", review=review)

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
            self.pull()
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


# ---- search index -----------------------------------------------------------------------------------------------

SCHEMA_VERSION = "7"            # 7: secx, the unstemmed words; 6: CRLF frontmatter is parsed


def _date_epoch(value: str, field_name: str) -> int:
    try:
        return int(time.mktime(time.strptime(str(value)[:10], "%Y-%m-%d")))
    except (ValueError, TypeError):
        raise StoreError(f"{field_name} must be a date like 2026-11-30") from None


class Index:
    """SQLite FTS5 over heading sections of every store, plus per-file metadata. Kept on the volume and keyed by
    each store's indexed HEAD, so a restart reindexes only what changed; delete the file to rebuild from git."""

    def __init__(self, path: str = ":memory:"):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.mu = threading.RLock()
        with self.mu:
            if path != ":memory:":
                self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
            row = self.db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
            if not row or row[0] != SCHEMA_VERSION:
                self.db.executescript("DROP TABLE IF EXISTS files; DROP TABLE IF EXISTS sec; "
                                      "DROP TABLE IF EXISTS heads; DROP TABLE IF EXISTS links; DROP TABLE IF EXISTS secx_words; "
                                      "DROP TABLE IF EXISTS secx;")
            self.db.executescript("""
              CREATE TABLE IF NOT EXISTS files(store TEXT, path TEXT, title TEXT, size INT, changed INT,
                                               revision TEXT, fm TEXT, r0 INT, r1 INT, PRIMARY KEY(store, path));
              CREATE VIRTUAL TABLE IF NOT EXISTS sec USING fts5(store UNINDEXED, path, heading, body, meta,
                                               start UNINDEXED, end UNINDEXED, tokenize='porter unicode61');
              -- the same sections' words as written (no stemming, no text, no positions: about 5% of the
              -- index), so search can tell 'generated' from 'general', which share the Porter stem 'gener'
              CREATE VIRTUAL TABLE IF NOT EXISTS secx USING fts5(path, heading, body, meta, content='',
                                               detail=none, tokenize='unicode61');
              CREATE VIRTUAL TABLE IF NOT EXISTS secx_words USING fts5vocab(secx, 'row');
              CREATE TABLE IF NOT EXISTS heads(store TEXT PRIMARY KEY, head TEXT);
              CREATE TABLE IF NOT EXISTS links(store TEXT, src TEXT, dst TEXT);
              CREATE INDEX IF NOT EXISTS links_dst ON links(store, dst);
              CREATE INDEX IF NOT EXISTS links_src ON links(store, src);""")
            self.db.execute("INSERT OR REPLACE INTO meta VALUES('schema', ?)", (SCHEMA_VERSION,))
            # search's scratch tables: this connection only, in memory (the image's root may be read-only)
            self.db.executescript("""PRAGMA temp_store = MEMORY;
              CREATE TEMP TABLE IF NOT EXISTS m(rid INTEGER PRIMARY KEY, store TEXT, path TEXT, b REAL);
              CREATE TEMP TABLE IF NOT EXISTS sg(rid INTEGER, g INTEGER, written INTEGER);
              CREATE INDEX IF NOT EXISTS temp.sg_rid ON sg(rid);""")
            self.db.commit()

    def index_file(self, store: Store, rel: str, changed: int | None = None, manifest: dict | None = None,
                   fresh: bool = False):
        """fresh: the store's rows were just cleared, so there is nothing to delete first."""
        m = manifest or store.manifest()
        f = store.path / rel
        with self.mu:
            if not fresh:
                old = self.db.execute("SELECT r0, r1 FROM files WHERE store=? AND path=?", (store.name, rel)).fetchone()
                if old and old[0] is not None:    # a file's sections have consecutive rowids: delete by range
                    self._drop_sec("rowid BETWEEN ? AND ?", old)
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
            ids = []
            for s in sections(text):
                rid = self.db.execute("INSERT INTO sec VALUES(?,?,?,?,?,?,?)", (store.name, rel, s["heading"] or title,
                                      s["body"], meta, s["start"], s["end"])).lastrowid
                self.db.execute("INSERT INTO secx(rowid, path, heading, body, meta) VALUES(?,?,?,?,?)",
                                (rid, rel, s["heading"] or title, s["body"], meta))
                ids.append(rid)
            self.db.executemany("INSERT INTO links VALUES(?,?,?)", [(store.name, rel, d) for d in page_links(rel, text)])
            self.db.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)",
                            (store.name, rel, title, len(data), changed or 0, blob_hash(data),
                             json.dumps(fm, default=str), min(ids) if ids else None, max(ids) if ids else None))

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
                self._drop_sec("store=?", (store.name,))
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
            self._drop_sec("store=?", (store.name,))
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

    def _drop_sec(self, where: str, args) -> None:
        """Delete sections from sec and secx. secx keeps no text, so FTS5 needs each row's words back to remove
        them: they come from sec, which indexed the same values. Caller holds self.mu."""
        self.db.execute(f"INSERT INTO secx(secx, rowid, path, heading, body, meta) SELECT 'delete', rowid, path, "
                        f"heading, body, meta FROM sec WHERE {where}", args)
        self.db.execute(f"DELETE FROM sec WHERE {where}", args)

    def forget(self, keep: set[str]) -> list[str]:
        """Drop every store not in keep (removed from the registry)."""
        with self.mu:
            gone = [r[0] for r in self.db.execute("SELECT store FROM heads").fetchall() if r[0] not in keep]
            for s in gone:
                self._drop_sec("store=?", (s,))
                for t in ("files", "heads", "links"):
                    self.db.execute(f"DELETE FROM {t} WHERE store=?", (s,))
            self.db.commit()
        return gone

    def search(self, query: str, stores: list[str], filters: dict | None = None, limit: int = 10,
               path: str | None = None, changed_after: str | None = None, changed_before: str | None = None,
               demote: dict[str, dict] | None = None, links_to: str | None = None
               ) -> list[dict]:
        """filters: frontmatter field -> exact value, a list (any of), or {"after": x, "before": y} (string
        order, so ISO dates work). A list-valued field matches if any element does. demote: store -> {paths:
        [globs], where: {field: [values]}}; demoted pages come after every page that isn't. One hit
        per page, with up to five of its other matching sections in `also`. Ranking: see _ranked."""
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
        where, args = [f"sec.store IN ({','.join('?' * len(stores))})"], list(stores)
        if links_to:
            target = links_to.strip().lstrip("/")
            with self.mu:
                row = self.db.execute("SELECT title, fm FROM files WHERE path=? AND store IN (%s) LIMIT 1"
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
        with self.mu:
            try:
                if q:
                    return self._ranked(groups, q, stores, where, args, limit, demote,
                                        quoted={x.strip().lower() for x in re.findall(r'"([^"]*)"', query)})
                rows = self.db.execute(
                    f"""SELECT sec.store, sec.path, sec.heading, sec.start, sec.end, files.title, files.revision,
                               substr(sec.body, 1, 160), files.fm, files.changed
                        FROM sec JOIN files ON files.store = sec.store AND files.path = sec.path
                        WHERE {' AND '.join(where)} ORDER BY files.changed DESC, sec.path, sec.start LIMIT ?""",
                    [*args, limit * 10]).fetchall()
            except sqlite3.OperationalError as e:
                raise StoreError(f"search failed: {e}")
            finally:
                self.db.commit()                          # end the transaction search's scratch tables opened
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

    COVERAGE_POWER = 3       # a page's bm25 is scaled by (its share of the query's weight) ** this
    STEM_ONLY = 0.5          # the weight a word keeps when a page has it only through its Porter stem
    COMMON = 0.3             # in a large index, a word in more than this share of sections is left out
    LARGE = 2000             # sections: below this every word counts (and costs little)

    def _ranked(self, groups, q, stores, where, args, limit, demote, quoted=frozenset()) -> list[dict]:
        """Rank pages by bm25, scaled by how much of the query each contains.

        Coverage is per page, over all its sections: a page whose title names the product and whose body says
        what failed has every word, though no one section does. Each query group (a word, a "phrase", or
        alternatives joined by OR) weighs its idf, so rare words count most and a missing 'the' or 'how' costs
        little; a word the page has only through its Porter stem ('general' for 'generated') keeps STEM_ONLY of
        its weight. A page's score is its best section's bm25 times (its share of the query's weight) **
        COVERAGE_POWER, so a page missing one of two rare words keeps an eighth of its score, and repeating the
        words it has can't lift it over the page that has them all. (Strict all-words-first did worse on real
        agent queries, which often add a word the answer page lacks.) The hit shows the page's section with the
        most of the query. Caller holds self.mu."""
        db = self.db
        # Words in most sections ('the', 'how', 'error' in a store of error reports) say nothing about which page
        # answers, and each costs a pass over nearly every section: leave them out when the query has others.
        sections_all = db.execute("SELECT sum(r1 - r0 + 1) FROM files").fetchone()[0] or 1
        def common(g):
            n = 0
            for t in g:
                w = t.strip('"').lower()
                if not re.fullmatch(r"\w+", w):
                    return False
                n += (db.execute("SELECT doc FROM secx_words WHERE term = ?", (w,)).fetchone() or (0,))[0]
            return n > self.COMMON * sections_all
        content = [g for g in groups if not (len(g) == 1 and g[0].strip('"').lower() in STOPWORDS - quoted)]
        rare = [g for g in content if not common(g)] if sections_all >= self.LARGE else content
        if rare and len(rare) < len(groups):
            groups, q = rare, " OR ".join(dict.fromkeys(t for g in rare for t in g))
        elif not rare:                                   # only common words: plain bm25, nothing to weigh
            groups = []
        pages = db.execute(f"SELECT count(*) FROM files WHERE store IN ({','.join('?' * len(stores))})",
                           stores).fetchone()[0] or 1
        join_files = "JOIN files ON files.store = sec.store AND files.path = sec.path" if any(
            "files." in w for w in where) else ""
        db.execute("DELETE FROM m"); db.execute("DELETE FROM sg")
        # every matching section once, with its bm25; then per group the sections that hold it, by stem and as
        # written (rowids only: the index answers those without reading a row)
        db.execute(f"""INSERT INTO m SELECT sec.rowid, sec.store, sec.path, bm25(sec, 0, 3.0, 4.0, 1.0, 2.0)
                       FROM sec {join_files} WHERE sec MATCH ? AND {' AND '.join(where)}""", [q, *args])
        for gi, g in enumerate(groups):
            db.execute(f"INSERT INTO sg SELECT rowid, {gi}, 0 FROM sec WHERE sec MATCH ?", [" OR ".join(g)])
            written = [as_written(t.strip('"')) for t in g]
            if all(written):
                db.execute(f"INSERT INTO sg SELECT rowid, {gi}, 1 FROM secx WHERE secx MATCH ?", [" OR ".join(written)])
            else:                                        # a phrase or a compound term: matches as written
                db.execute(f"INSERT INTO sg SELECT rid, {gi}, 1 FROM sg WHERE g = {gi}")
        # a page has a group if it matches by stem (an as-written form alone, in a page that doesn't, isn't the
        # word as searched); it has it as written if any of its sections does
        have = db.execute("SELECT m.store, m.path, sg.g, max(sg.written) FROM sg JOIN m ON m.rid = sg.rid "
                          "GROUP BY m.store, m.path, sg.g HAVING min(sg.written) = 0").fetchall()
        df = Counter(g for _, _, g, _ in have)
        idf = [math.log(1 + (pages - df.get(gi, 0) + 0.5) / (df.get(gi, 0) + 0.5)) for gi in range(len(groups))]
        total = sum(idf) or 1.0
        page: dict[tuple, dict] = {}
        for st, path, g, written in have:
            p = page.setdefault((st, path), {"w": 0.0, "mask": 0})
            p["w"] += idf[g] * (1 if written else self.STEM_ONLY)
            p["mask"] |= 1 << g
        fm_col, fm_join = ("files.fm", "JOIN files ON files.store = m.store AND files.path = m.path") if demote \
            else ("NULL", "")
        for st, path, b, fm in db.execute(f"SELECT m.store, m.path, min(m.b), {fm_col} FROM m {fm_join} "
                                          f"GROUP BY m.store, m.path"):
            p = page.setdefault((st, path), {"w": total, "mask": 0})
            p["score"] = b * (p["w"] / total) ** self.COVERAGE_POWER
            p["low"] = self._demoted(demote, st, path, fm)
        top = sorted(page, key=lambda k: (page[k]["low"], page[k]["score"], k))[:limit]
        informative = [gi for gi in range(len(groups)) if df.get(gi, 0) <= pages / 4] or list(range(len(groups)))
        label = lambda gi: " OR ".join(t.strip('"') for t in groups[gi])
        out = []
        for k in top:
            p = page[k]
            r0, r1 = db.execute("SELECT r0, r1 FROM files WHERE store = ? AND path = ?", k).fetchone()
            rows = db.execute("SELECT m.rid, m.b, (SELECT count(DISTINCT g) FROM sg WHERE sg.rid = m.rid AND "
                              "sg.written = 0) FROM m "
                              "WHERE m.rid BETWEEN ? AND ?", (r0, r1)).fetchall()
            rows.sort(key=lambda x: (-x[2], x[1]))      # the section with the most of the query, then by bm25
            r = db.execute("""SELECT sec.store, sec.path, sec.heading, sec.start, sec.end, files.title, files.revision,
                                     snippet(sec, 3, '**', '**', '…', 16), files.changed
                              FROM sec JOIN files ON files.store = sec.store AND files.path = sec.path
                              WHERE sec MATCH ? AND sec.rowid = ?""", (q, rows[0][0])).fetchone()
            h = self._hit(r[:8], r[8])
            got = [gi for gi in range(len(groups)) if p["mask"] >> gi & 1]
            if groups:
                h["matched"] = [label(gi) for gi in got]
            lacking = [label(gi) for gi in informative if gi not in got]
            if lacking:
                h["missing"] = lacking
            also = sorted(rows[1:], key=lambda x: x[1])[:5]
            if also:
                h["also"] = [{"heading": a[0], "lines": f"{a[1]}-{a[2]}"} for a in db.execute(
                    f"SELECT heading, start, end FROM sec WHERE rowid IN ({','.join('?' * len(also))}) ORDER BY start",
                    [x[0] for x in also])]
            out.append(h)
        return out

    def listing(self, store: str, prefix: str = "") -> list[dict]:
        p = prefix.lstrip("/")
        with self.mu:
            rows = self.db.execute("SELECT path, title, size, changed FROM files WHERE store=? AND path >= ? AND "
                                   "path < ? ORDER BY path", (store, p, p + "\U0010ffff")).fetchall()
        return [{"path": r[0], "title": r[1], "size": r[2],
                 "changed": time.strftime("%Y-%m-%d", time.gmtime(r[3])) if r[3] else None} for r in rows]

    def head(self, store: str) -> str | None:
        """The commit the store's index reflects."""
        with self.mu:
            r = self.db.execute("SELECT head FROM heads WHERE store=?", (store,)).fetchone()
        return r[0] if r else None

    def stats(self, store: str) -> tuple[int, int]:
        with self.mu:
            r = self.db.execute("SELECT count(*), coalesce(sum(size),0) FROM files WHERE store=?", (store,)).fetchone()
        return r[0], r[1]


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
