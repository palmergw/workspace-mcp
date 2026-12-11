#!/usr/bin/env python3
"""Make GitHub (github.com or GHES) match the store registry. Standard library only. Dry run unless --apply.

  provision.py REGISTRY_DIR [--apply]

REGISTRY_DIR holds settings.yaml and stores/<name>.yaml (see registry-example/). For each store it:
  1. creates the repo if missing: a workspace from the store template, a mirror empty (its sync job fills it);
  2. upserts the ruleset 'knowledge-store' on the default branch:
       workspace: changes only by pull request (code-owner review), except the service's App, which pushes
                  agent and people's edits directly;
       mirror:    no one but the mirror's sync App may update the branch;
       both:      no deletion, no force-push;
  3. gives the owners team maintain and each readers team pull (people browsing GHES; the service does not use
     this for access, which the MCP gateway decides);
  4. archives the repo when the registry says archived: true.
It never deletes a repo, and never changes one the registry doesn't name.

Token: GH_TOKEN, an org admin's token or an App installation token with administration and members rights.
The service and sync Apps are installed on the whole organisation once, by hand; that is what gives them access
to every new repo without a per-store step.
"""
from __future__ import annotations

import argparse, base64, json, os, sys, time, urllib.error, urllib.request
from pathlib import Path

try:
    import yaml
except ImportError:                          # PyYAML is the one non-stdlib need; fall back to JSON-only YAML
    yaml = None

RULESET = "knowledge-store"


def load(path: Path):
    text = path.read_text()
    if yaml:
        return yaml.safe_load(text) or {}
    return json.loads(text)


class GitHub:
    def __init__(self, api: str, token: str, apply: bool):
        self.api, self.token, self.apply, self.log = api.rstrip("/"), token, apply, []

    def req(self, method: str, path: str, body: dict | None = None, write: bool = False):
        if write:
            self.log.append((method, path, body))
            print(f"{'APPLY' if self.apply else 'PLAN '} {method} {path}" + (f" {json.dumps(body)}" if body else ""))
            if not self.apply:
                return {}
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.api + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "knowledge-provision",
            **({"Content-Type": "application/json"} if data else {})})
        try:
            with urllib.request.urlopen(r, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            if e.code == 404 and not write:
                return None
            raise SystemExit(f"{method} {path}: HTTP {e.code} {e.read()[:300]!r}")


def ruleset_body(kind: str, service_app: int, sync_app: int | None) -> dict:
    base = {"name": RULESET, "target": "branch", "enforcement": "active",
            "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}}}
    rules = [{"type": "deletion"}, {"type": "non_fast_forward"}]
    if kind == "workspace":
        rules.append({"type": "pull_request", "parameters": {
            "required_approving_review_count": 1, "require_code_owner_review": True,
            "dismiss_stale_reviews_on_push": True, "require_last_push_approval": False,
            "required_review_thread_resolution": False}})
        bypass = [{"actor_id": service_app, "actor_type": "Integration", "bypass_mode": "always"}]
    else:
        rules.append({"type": "update", "parameters": {"update_allows_fetch_and_merge": False}})
        bypass = [{"actor_id": sync_app, "actor_type": "Integration", "bypass_mode": "always"}] if sync_app else []
    return {**base, "rules": rules, "bypass_actors": bypass}


def set_codeowners(gh: GitHub, org: str, repo: str, team: str):
    """Name the owners team in the new repo's CODEOWNERS (the template has a placeholder). Runs before the ruleset
    exists, so a direct commit is allowed."""
    cur = None
    for _ in range(10 if gh.apply else 1):          # a generated repo takes a moment to get its files
        cur = gh.req("GET", f"/repos/{org}/{repo}/contents/CODEOWNERS") if gh.apply else {"sha": "<new>", "content": ""}
        if cur:
            break
        time.sleep(3)
    if not cur:
        raise SystemExit(f"{org}/{repo}: CODEOWNERS not found after generating from the template")
    text = base64.b64decode(cur.get("content") or "").decode() if gh.apply else "@ORG/OWNERS-TEAM"
    text = text.replace("@ORG/OWNERS-TEAM", f"@{org}/{team}")
    gh.req("PUT", f"/repos/{org}/{repo}/contents/CODEOWNERS", {
        "message": f"Owners: {team}", "content": base64.b64encode(text.encode()).decode(), "sha": cur["sha"]},
        write=True)


def plan(registry: Path, gh: GitHub) -> int:
    settings = load(registry / "settings.yaml")
    org, template = settings["org"], settings["template"]
    service_app = int(settings["service_app_id"])
    sync_apps = {k: int(v) for k, v in (settings.get("sync_apps") or {}).items()}
    problems = 0
    for f in sorted((registry / "stores").glob("*.yaml")):
        d = load(f) or {}
        name = d.get("name") or f.stem
        repo = str(d.get("repo", "")).removesuffix(".git").rstrip("/").split("/")[-1]
        kind = d.get("kind", "workspace")
        if not repo or kind not in ("workspace", "mirror"):
            print(f"SKIP  {name}: needs repo and kind workspace|mirror")
            problems += 1
            continue
        sync_app = sync_apps.get(d.get("writer", "")) if kind == "mirror" else None
        if kind == "mirror" and not sync_app:
            print(f"SKIP  {name}: mirror needs writer naming one of settings.sync_apps {sorted(sync_apps)}")
            problems += 1
            continue
        print(f"--    {name}: {org}/{repo} ({kind})")
        cur = gh.req("GET", f"/repos/{org}/{repo}")
        if cur is None:
            if d.get("archived"):
                continue
            if kind == "workspace":
                t_owner, t_repo = template.split("/")
                gh.req("POST", f"/repos/{t_owner}/{t_repo}/generate", {
                    "owner": org, "name": repo, "private": True, "include_all_branches": False,
                    "description": str(d.get("purpose") or f"Knowledge store {name}")[:300]}, write=True)
                if d.get("owners"):
                    set_codeowners(gh, org, repo, d["owners"])
            else:
                gh.req("POST", f"/orgs/{org}/repos", {
                    "name": repo, "private": True, "auto_init": True,
                    "description": str(d.get("purpose") or f"Knowledge mirror {name}")[:300]}, write=True)
        elif cur.get("archived"):
            if not d.get("archived"):
                print(f"NOTE  {name}: repo is archived on GitHub but not in the registry; unarchive by hand")
            continue
        if d.get("archived"):
            gh.req("PATCH", f"/repos/{org}/{repo}", {"archived": True}, write=True)
            continue
        body = ruleset_body(kind, service_app, sync_app)
        existing = gh.req("GET", f"/repos/{org}/{repo}/rulesets") if cur is not None else []
        rid = next((r["id"] for r in existing or [] if r.get("name") == RULESET), None)
        if rid:
            gh.req("PUT", f"/repos/{org}/{repo}/rulesets/{rid}", body, write=True)
        else:
            gh.req("POST", f"/repos/{org}/{repo}/rulesets", body, write=True)
        for team, perm in [(d.get("owners"), "maintain")] + [(t, "pull") for t in d.get("readers") or []]:
            if team:
                gh.req("PUT", f"/orgs/{org}/teams/{team}/repos/{org}/{repo}", {"permission": perm}, write=True)
    return problems


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("registry", type=Path)
    ap.add_argument("--apply", action="store_true", help="make the changes (default: print the plan)")
    a = ap.parse_args()
    settings = load(a.registry / "settings.yaml")
    token = os.environ.get("GH_TOKEN")
    if not token:
        sys.exit("set GH_TOKEN")
    gh = GitHub(settings.get("github_api", "https://api.github.com"), token, a.apply)
    problems = plan(a.registry, gh)
    print(f"\n{len(gh.log)} change(s) {'made' if a.apply else 'planned'}; {problems} problem(s)")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
