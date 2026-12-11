"""provision.py against a fake GitHub API: what it creates, and that a dry run changes nothing."""
import base64, importlib.util, json, shutil, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1] / "provision"
spec = importlib.util.spec_from_file_location("provision", HERE / "provision.py")
provision = importlib.util.module_from_spec(spec)
spec.loader.exec_module(provision)


@pytest.fixture
def api():
    state = {"repos": {"kw-payments-docs": {"archived": False}}, "rulesets": {"kw-payments-docs": [
        {"id": 9, "name": "knowledge-store"}]}, "calls": []}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def _send(self, code, body=None):
            data = json.dumps(body).encode() if body is not None else b""
            self.send_response(code); self.send_header("Content-Length", str(len(data))); self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            state["calls"].append(("GET", self.path))
            parts = self.path.split("/")
            if self.path.endswith("/contents/CODEOWNERS"):
                return self._send(200, {"sha": "abc", "content": base64.b64encode(b"* @ORG/OWNERS-TEAM\n").decode()})
            if self.path.endswith("/rulesets"):
                return self._send(200, state["rulesets"].get(parts[3], []))
            repo = parts[3]
            return self._send(200, state["repos"][repo]) if repo in state["repos"] else self._send(404, {})

        def _write(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n)) if n else None
            state["calls"].append((self.command, self.path, body))
            if self.path.endswith("/generate"):
                state["repos"][body["name"]] = {"archived": False}
            return self._send(201, {})
        do_POST = do_PUT = do_PATCH = _write

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", state
    srv.shutdown()


def registry(tmp_path):
    reg = tmp_path / "reg"
    shutil.copytree(HERE / "registry-example", reg)
    (reg / "stores/old.yaml").write_text("repo: https://x/knowledge/kw-old.git\nkind: workspace\narchived: true\n")
    return reg


def test_apply_creates_protects_and_shares(api, tmp_path):
    url, state = api
    state["repos"]["kw-old"] = {"archived": False}
    gh = provision.GitHub(url, "t", apply=True)
    assert provision.plan(registry(tmp_path), gh) == 0
    writes = [c for c in state["calls"] if c[0] != "GET"]
    by = {(m, p): b for m, p, b in writes}
    assert by[("POST", "/repos/knowledge/store-template/generate")]["name"] == "kw-payments-workspace"
    assert base64.b64decode(by[("PUT", "/repos/knowledge/kw-payments-workspace/contents/CODEOWNERS")]["content"]) \
        == b"* @knowledge/payments-kw-owners\n"
    ws_rules = by[("POST", "/repos/knowledge/kw-payments-workspace/rulesets")]
    assert {r["type"] for r in ws_rules["rules"]} == {"deletion", "non_fast_forward", "pull_request"}
    assert ws_rules["bypass_actors"] == [{"actor_id": 101, "actor_type": "Integration", "bypass_mode": "always"}]
    mirror = by[("PUT", "/repos/knowledge/kw-payments-docs/rulesets/9")]                 # updated, not duplicated
    assert {r["type"] for r in mirror["rules"]} == {"deletion", "non_fast_forward", "update"}
    assert mirror["bypass_actors"][0]["actor_id"] == 102
    assert by[("POST", "/orgs/knowledge/repos")]["name"] == "kw-backlog"                   # mirrors start empty
    assert by[("PUT", "/orgs/knowledge/teams/payments-kw-owners/repos/knowledge/kw-payments-workspace")] == \
        {"permission": "maintain"}
    assert by[("PUT", "/orgs/knowledge/teams/payments/repos/knowledge/kw-payments-workspace")] == {"permission": "pull"}
    assert by[("PATCH", "/repos/knowledge/kw-old")] == {"archived": True}
    assert not any(m == "DELETE" for m, *_ in writes)


def test_dry_run_changes_nothing(api, tmp_path):
    url, state = api
    gh = provision.GitHub(url, "t", apply=False)
    assert provision.plan(registry(tmp_path), gh) == 0
    assert all(c[0] == "GET" for c in state["calls"]) and len(gh.log) >= 8


def test_bad_entries_are_reported(api, tmp_path):
    url, _ = api
    reg = registry(tmp_path)
    (reg / "stores/x.yaml").write_text("repo: https://x/knowledge/kw-x.git\nkind: mirror\nwriter: nobody\n")
    assert provision.plan(reg, provision.GitHub(url, "t", apply=False)) == 1
