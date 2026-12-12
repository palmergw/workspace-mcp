"""Which stores exist, and the credentials to reach them.

A store comes from the registry (WS_REGISTRY) or, for small deployments, from WS_STORES. The registry is a git
repo (or a local folder) with one file per store, stores/<name>.yaml, changed by reviewed pull request; the
service rereads it on every sync, so adding, archiving or removing a store needs no deploy:

  repo: https://ghes.example.com/knowledge/kw-payments-workspace.git   # required
  branch: main                     # default main
  default_search: true             # searched when a caller names no stores (default true)
  instructions: full               # full: its rules go in every client's instructions; summary: one line, rules
                                   # returned on first use (default: full if default_search, else summary)
  archived: false                  # true: served read-only
  instance: default                # which service instance serves it (WS_INSTANCE). Access is per instance: a
                                   # store with a narrower audience goes on its own instance, behind its own
                                   # gateway route granted to that audience
  owners: payments-kw-owners       # informational here; used by the provisioning job
  purpose: ...                     # informational here; store.yaml's purpose is what agents see
  web_url: https://git.example.com/kb/payments   # where people view the repo (links in results), when it can't
                                   # be derived from an https or ssh remote. GitHub-style /blob/ and /commit/ paths

Direct callers can come from the registry too: callers/<name>.yaml holding `token_sha256: <hex>` (the sha256 of
the caller's token, never the token). They are reread with the stores, so adding a file lets that caller in after
one sync and deleting it shuts them out. WS_CALLERS names such a folder for deployments without a registry.

Git credentials: a GitHub App installation token for https:// remotes when WS_GITHUB_APP_ID is set (no keys per
repo), else an SSH deploy key per store (WS_GIT_SSH_KEY_B64_<STORE>, falling back to WS_GIT_SSH_KEY_B64).
"""
from __future__ import annotations

import base64, calendar, json, logging, re, threading, time, urllib.parse, urllib.request
from dataclasses import dataclass
from pathlib import Path

import yaml

log = logging.getLogger("workspace-mcp")

STORE_NAME = re.compile(r"[a-z0-9][a-z0-9\-]{0,62}")


@dataclass(frozen=True)
class StoreSpec:
    name: str
    repo: str
    branch: str = "main"
    default_search: bool | None = None
    instructions: str | None = None
    archived: bool = False
    instance: str = "default"
    web_url: str | None = None


def _spec(name: str, d: dict, origin: str) -> StoreSpec:
    if not STORE_NAME.fullmatch(name):
        raise ValueError(f"{origin}: bad store name {name!r} (lower-case letters, digits and -)")
    if not isinstance(d, dict) or not d.get("repo"):
        raise ValueError(f"{origin}: {name} needs repo")
    inst = d.get("instructions")
    if inst not in (None, "full", "summary"):
        raise ValueError(f"{origin}: {name}: instructions must be full or summary")
    ds = d.get("default_search")
    return StoreSpec(name=name, repo=str(d["repo"]), branch=str(d.get("branch") or "main"),
                     default_search=None if ds is None else bool(ds), instructions=inst,
                     archived=bool(d.get("archived", False)), instance=str(d.get("instance") or "default"),
                     web_url=str(d["web_url"]).rstrip("/") if d.get("web_url") else None)


CALLER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@\-]{0,99}")


def load_callers(folder: Path) -> dict[str, str]:
    """callers/<name>.yaml -> {name: sha256 hex}. A missing folder is no callers; a bad file stops the load, so a
    typo can't silently shut everyone out or let a raw token sit in the repo."""
    out = {}
    if not folder.is_dir():
        return out
    for f in sorted(folder.glob("*.yaml")):
        d = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        name = str(d.get("name") or f.stem) if isinstance(d, dict) else f.stem
        if not isinstance(d, dict) or set(d) - {"name", "token_sha256", "note"}:
            raise ValueError(f"callers/{f.name}: only name, token_sha256 and note are allowed (never the token itself)")
        h = str(d.get("token_sha256") or "").strip().lower()
        if not CALLER_NAME.fullmatch(name) or not re.fullmatch(r"[0-9a-f]{64}", h):
            raise ValueError(f"callers/{f.name}: needs a usable name and token_sha256 (64 hex characters)")
        out[name] = h
    return out


def parse_ws_stores(value: str) -> list[StoreSpec]:
    """WS_STORES: name=git-url[#branch];..."""
    out = []
    for item in filter(None, (x.strip() for x in (value or "").split(";"))):
        name, _, url = item.partition("=")
        url, _, branch = url.partition("#")
        out.append(_spec(name.strip(), {"repo": url.strip(), "branch": branch.strip() or "main"}, "WS_STORES"))
    return out


def load_registry(root: Path) -> list[StoreSpec]:
    """stores/<name>.yaml under root (or root itself as a folder of them), or a single file with `stores: {name: {...}}`.
    A file that doesn't parse stops the load: serving a partial registry would silently drop stores."""
    if root.is_file():
        doc = yaml.safe_load(root.read_text(encoding="utf-8")) or {}
        return [_spec(n, d, str(root)) for n, d in sorted((doc.get("stores") or {}).items())]
    folder = root / "stores" if (root / "stores").is_dir() else root
    out = []
    for f in sorted(folder.glob("*.yaml")):
        d = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        out.append(_spec(str(d.get("name") or f.stem), d, f"{folder.name}/{f.name}"))
    names = [s.name for s in out]
    dupes = {n for n in names if names.count(n) > 1}
    if dupes:
        raise ValueError(f"registry: duplicate store names {sorted(dupes)}")
    return out


class GitHubApp:
    """Installation tokens for a GitHub App (github.com or GHES): one App, installed on the stores' organisation,
    replaces a deploy key per repo. A token is minted per installation and reused until 5 minutes before it
    expires."""

    def __init__(self, app_id: str, private_key_pem: str, api_url: str = "https://api.github.com"):
        self.app_id, self.key, self.api = str(app_id), private_key_pem, api_url.rstrip("/")
        self._inst: dict[tuple[str, str], int] = {}
        self._tok: dict[int, tuple[str, float]] = {}
        self._mu = threading.Lock()

    def _jwt(self) -> str:
        import jwt
        now = int(time.time())
        return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self.app_id}, self.key, algorithm="RS256")

    def _call(self, method: str, path: str, body: dict | None = None, token: str | None = None):
        """As the App (a JWT), or as an installation when token is given."""
        req = urllib.request.Request(self.api + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None, headers={
            "Authorization": f"Bearer {token or self._jwt()}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "workspace-mcp",
            **({"Content-Type": "application/json"} if body is not None else {})})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read() or b"{}")

    def open_pr(self, owner: str, repo: str, head: str, base: str, title: str, body: str) -> str:
        """The open pull request from head, or a new one. Needs the App's Pull requests: write permission."""
        tok = self.token(owner, repo)
        q = urllib.parse.urlencode({"head": f"{owner}:{head}", "base": base, "state": "open"})
        found = self._call("GET", f"/repos/{owner}/{repo}/pulls?{q}", token=tok)
        if found:
            return found[0]["html_url"]
        return self._call("POST", f"/repos/{owner}/{repo}/pulls",
                          {"title": title, "head": head, "base": base, "body": body}, token=tok)["html_url"]

    def pr_opener(self, remote: str):
        owner, repo = self.owner_repo(remote)
        return lambda head, base, title, body: self.open_pr(owner, repo, head, base, title, body)

    @staticmethod
    def owner_repo(remote: str) -> tuple[str, str]:
        parts = urllib.parse.urlparse(remote).path.strip("/").removesuffix(".git").split("/")
        if len(parts) < 2:
            raise ValueError(f"not an owner/repo URL: {remote}")
        return parts[-2], parts[-1]

    def token(self, owner: str, repo: str) -> str:
        with self._mu:
            inst = self._inst.get((owner, repo))
            if inst is None:
                inst = int(self._call("GET", f"/repos/{owner}/{repo}/installation")["id"])
                self._inst[(owner, repo)] = inst
            tok = self._tok.get(inst)
            if tok and tok[1] - 300 > time.time():
                return tok[0]
            r = self._call("POST", f"/app/installations/{inst}/access_tokens")
            exp = calendar.timegm(time.strptime(r["expires_at"], "%Y-%m-%dT%H:%M:%SZ"))
            self._tok[inst] = (r["token"], exp)
            return r["token"]

    def provider(self, remote: str):
        owner, repo = self.owner_repo(remote)
        return lambda: self.token(owner, repo)


def decode_key(b64: str) -> str:
    return base64.b64decode(b64).decode()
