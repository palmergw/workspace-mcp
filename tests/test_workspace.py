"""Tests: a bare repo stands in for GitHub; a second clone plays another writer. From the repo root:
  uv run --no-project --with-requirements requirements-dev.txt python -m pytest -q
(or plain `pytest -q` with requirements-dev.txt installed). WS_SLOW=1 adds the 30,000-file index test. On Windows
the tests that need POSIX features are skipped, each with its reason; see conftest.py for what keeps the rest the
same on every OS."""
import asyncio, concurrent.futures, dataclasses, json, logging, os, random, re, signal, socket, subprocess, sys, \
    threading, time
from pathlib import Path

import httpx2 as httpx
import pytest
import uvicorn

from workspace.auth import Auth
from workspace.server import BASE_INSTRUCTIONS, Service, asgi, build_mcp
from workspace.store import Identity, Index, Store, StoreError, as_written, blob_hash, find_secrets, read_view, sections

WINDOWS = sys.platform == "win32"
needs_symlinks = pytest.mark.skipif(WINDOWS, reason="creating symlinks needs Developer Mode or admin on Windows")

AGENT = Identity("agent-test", client="pytest", session="s1")
OWNER = Identity("owner", client="pytest", session="s2")
SOMEONE = Identity("someone", client="pytest")

PAGE = """---
title: "Traefik & forward-auth"
type: "service"
status: "running"
tags: [ingress, tls]
---

## Status

Running on host-a since 2026-11-01.

## Runbooks

Restart with `docker restart traefik`.

### Certificates

Renewal is automatic. Renewal logs go to stdout.

## Gotchas

Renewal fails if port 80 is closed.
"""

WS_YAML = "name: ws\nkind: workspace\nprotected: [handbook/]\n"


def sh(*a, cwd=None):
    subprocess.run(a, cwd=cwd, check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=120)


def commit_all(repo, msg="m"):
    sh("git", "-c", "user.name=s", "-c", "user.email=s@x", "add", "-A", cwd=repo)
    sh("git", "-c", "user.name=s", "-c", "user.email=s@x", "commit", "-q", "-m", msg, cwd=repo)


@pytest.fixture
def env(tmp_path):
    bare = tmp_path / "remote.git"
    sh("git", "init", "-q", "--bare", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    sh("git", "clone", "-q", str(bare), str(seed))
    (seed / "store.yaml").write_text(WS_YAML)
    (seed / "handbook").mkdir()
    (seed / "handbook/rules.md").write_text("# Rules\n\nAgents may not loosen these.\n")
    (seed / "notes").mkdir()
    (seed / "notes/traefik.md").write_text(PAGE)
    (seed / "notes/mqtt.md").write_text('---\ntitle: "MQTT broker"\nstatus: "running"\nverified: "2026-11-20"\n'
                                          '---\n\n## Status\n\n'
                                          "Mosquitto listens on 1883 behind the ingress VIP. The router must "
                                          "never forward 1883 to the internet.\n")
    for k, v in {"user.name": "seed", "user.email": "seed@x"}.items():
        sh("git", "config", k, v, cwd=seed)
    sh("git", "add", "-A", cwd=seed)
    sh("git", "commit", "-q", "-m", "seed", cwd=seed)
    sh("git", "push", "-q", "origin", "main", cwd=seed)
    mirror = tmp_path / "mirror"
    sh("git", "init", "-q", "-b", "main", str(mirror))
    (mirror / "store.yaml").write_text("name: docs\nkind: mirror\n")
    (mirror / "a.md").write_text("# Docs\n\nRead-only mirror page about backups.\n")
    commit_all(mirror)
    ws = Store("ws", tmp_path / "svc" / "ws", str(bare))
    ws.ensure_clone()
    docs = Store("docs", mirror, None)
    auth = Auth(tokens={"agent-test": "tok-agent", "owner": "tok-owner"}, gateways={"gw": "tok-gw"})
    svc = Service({"ws": ws, "docs": docs}, auth, max_chars=400)
    svc.sync_all(full=True)
    return {"svc": svc, "ws": ws, "seed": seed, "bare": bare, "mirror": mirror, "docs": docs, "tmp": tmp_path}


def rev(store, path):
    return store.read_raw(path)[1]


def remote_log(bare, fmt="%an|%(trailers:key=Client,valueonly,separator=%x2c)|%s"):
    return subprocess.run(["git", "--git-dir", str(bare), "log", f"--format={fmt}"], capture_output=True,
                          text=True).stdout.strip().split("\n")


def push_owner_change(env, files: dict[str, str | None]):
    """What owners do for store.yaml and protected pages: commit straight to the repo (a merged pull request)."""
    seed = env["seed"]
    sh("git", "pull", "-q", "origin", "main", cwd=seed)
    for rel, text in files.items():
        if text is None:
            (seed / rel).unlink()
            continue
        (seed / rel).parent.mkdir(parents=True, exist_ok=True)
        (seed / rel).write_text(text)
    sh("git", "add", "-A", cwd=seed)
    sh("git", "commit", "-q", "-m", "owner change", cwd=seed)
    sh("git", "push", "-q", "origin", "main", cwd=seed)
    env["svc"].sync_all()


# ---- writes --------------------------------------------------------------------------------------------------

def test_edit_commits_as_caller_and_pushes(env):
    svc, ws = env["svc"], env["ws"]
    r = svc.t_edit(AGENT, "ws", "notes/traefik.md", "since 2026-11-01", "since 2026-11-02",
                   rev(ws, "notes/traefik.md"))
    assert r["revision"] == rev(ws, "notes/traefik.md") and set(r) == {"store", "path", "revision", "commit"}
    assert remote_log(env["bare"])[0].startswith("agent-test|pytest|Edit notes/traefik.md")


def test_stale_revision_refused_without_echoing_the_current_one(env):
    svc, ws = env["svc"], env["ws"]
    old = rev(ws, "notes/traefik.md")
    svc.t_edit(OWNER, "ws", "notes/traefik.md", "host-a", "host-b", old)
    with pytest.raises(StoreError, match=r"changed since you read it \(changed by owner\), and the change overlaps "
                                         r"the text you are changing\. Read it again") as e:
        svc.t_edit(AGENT, "ws", "notes/traefik.md", "Running on host-a", "Runs on host-a", old)
    assert rev(ws, "notes/traefik.md") not in str(e.value)
    with pytest.raises(StoreError, match="'PLACEHOLDER' is not a revision: give the 40-character revision"):
        svc.t_edit(AGENT, "ws", "notes/traefik.md", "Restart", "Reload", "PLACEHOLDER")
    with pytest.raises(StoreError, match=r"1111111111\d\d… is not a revision of notes/traefik.md \(in its last 500"):
        svc.t_edit(AGENT, "ws", "notes/traefik.md", "Restart", "Reload", "1" * 40)     # a mistyped hash
    with pytest.raises(StoreError, match=r"your old text isn't in the version you named \(.{12}…\): old text found "
                                         r"0 times"):
        svc.t_edit(AGENT, "ws", "notes/traefik.md", "host-b", "host-c", old)        # quoted from a later read


def test_change_by_another_writer_is_seen_before_the_check(env):
    svc, ws, seed = env["svc"], env["ws"], env["seed"]
    old = rev(ws, "notes/traefik.md")
    p = seed / "notes/traefik.md"
    p.write_text(p.read_text().replace("host-a", "elsewhere"))
    sh("git", "commit", "-qam", "other writer", cwd=seed)
    sh("git", "push", "-q", "origin", "main", cwd=seed)
    with pytest.raises(StoreError, match="changed since you read it"):
        svc.t_edit(AGENT, "ws", "notes/traefik.md", "Running on host-a", "Runs on host-a", old)
    r = svc.t_edit(AGENT, "ws", "notes/traefik.md", "Restart", "Reload", old)    # elsewhere: merged
    assert "merged" in r and "elsewhere" in ws.read_raw("notes/traefik.md")[0]


def test_edits_to_other_parts_of_a_page_merge_instead_of_being_refused(env):
    """The revision is the whole page's; an edit whose lines nobody else touched since is merged (lines= still
    means the lines the caller read). Edits from many agents at once, to their own sections, each land first time."""
    svc, ws = env["svc"], env["ws"]
    page = "# Board\n\n" + "".join(f"## Team {i}\n\nstatus: open\n\n" for i in range(8))
    svc.t_create(OWNER, "ws", "notes/board.md", page)
    r0 = rev(ws, "notes/board.md")
    errors = []

    def one(i):
        try:
            svc.t_edit(Identity(f"agent-{i}", "pytest"), "ws", "notes/board.md", "status: open",
                       f"status: done by {i}", r0, heading=f"Team {i}")
        except StoreError as e:
            errors.append(str(e))
    threads = [threading.Thread(target=one, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    text = ws.read_raw("notes/board.md")[0]
    assert not errors and all(f"status: done by {i}" in text for i in range(8)) and "open" not in text
    r1 = svc.t_read(AGENT, "ws", "notes/board.md")["revision"]
    svc.t_edit(OWNER, "ws", "notes/board.md", "# Board", "# Board (week 50)", r1)
    r = svc.t_edit(AGENT, "ws", "notes/board.md", "done by 7", "closed", r1, lines="31-33")   # lines as read
    assert r["merged"].startswith("others changed this page") and "# Board (week 50)" in ws.read_raw(
        "notes/board.md")[0] and "status: closed" in ws.read_raw("notes/board.md")[0]
    with pytest.raises(StoreError, match="overlaps the text you are changing"):
        svc.t_edit(AGENT, "ws", "notes/board.md", "status: open", "status: held", r0, heading="Team 6")
    with pytest.raises(StoreError, match="is not a revision of notes/board.md"):
        svc.t_edit(AGENT, "ws", "notes/board.md", "x", "y", "0" * 40)              # not a past revision


def test_merge_refuses_overlaps_and_lines_added_at_one_spot():
    from workspace.store import merge_text
    base = b"# Log\n\n- a\n\n## Notes\n\nx\n"
    assert merge_text(base.replace(b"x", b"y"), base, base.replace(b"- a", b"- A")) == \
        base.replace(b"x", b"y").replace(b"- a", b"- A")                                  # apart: merged
    assert merge_text(base + b"- b\n", base, base + b"- b\n") == base + b"- b\n"          # the same change once
    assert merge_text(base.replace(b"- a", b"- A"), base, base.replace(b"- a", b"- aa")) is None   # same line
    assert merge_text(base + b"- b\n", base, base + b"- c\n") is None                    # added at one spot
    crlf = base.replace(b"\n", b"\r\n")
    assert merge_text(crlf.replace(b"x", b"y"), crlf, crlf.replace(b"- a", b"- A")) == \
        crlf.replace(b"x", b"y").replace(b"- a", b"- A")


def test_entries_added_at_one_spot_by_edit_conflict_and_append_does_not(env):
    """Two agents adding lines at the same spot with edit: the second is refused (it may contradict the first);
    append is the way to add to a log."""
    svc, ws = env["svc"], env["ws"]
    svc.t_create(OWNER, "ws", "notes/elog.md", "# Log\n\n- start\n")
    r0 = rev(ws, "notes/elog.md")
    svc.t_edit(AGENT, "ws", "notes/elog.md", "- start", "- start\n- e1", r0)
    with pytest.raises(StoreError) as e:
        svc.t_edit(OWNER, "ws", "notes/elog.md", "- start", "- start\n- e2", r0)
    msg = str(e.value)
    assert "others added lines at the same place" in msg and "They added: '- e1'." in msg and "append=" in msg
    assert "overlaps" not in msg
    svc.t_edit(OWNER, "ws", "notes/elog.md", append="- e2")
    assert ws.read_raw("notes/elog.md")[0] == "# Log\n\n- start\n- e1\n- e2\n"
    r1 = rev(ws, "notes/elog.md")                       # they added, but I change the line: a real overlap
    svc.t_edit(AGENT, "ws", "notes/elog.md", "- e2", "- e2\n- e3", r1)
    with pytest.raises(StoreError, match="overlaps the text you are changing"):
        svc.t_edit(OWNER, "ws", "notes/elog.md", "- e2", "- e2 (done)", r1)
    r2 = rev(ws, "notes/elog.md")                       # I add, but they changed the line: a real overlap
    svc.t_edit(AGENT, "ws", "notes/elog.md", "- e3", "- e3 (done)", r2)
    with pytest.raises(StoreError, match="overlaps the text you are changing"):
        svc.t_edit(OWNER, "ws", "notes/elog.md", "- e3", "- e3\n- e4", r2)


def test_lines_added_and_conflict_hunks():
    from workspace.store import conflict_hunks, lines_added
    assert lines_added(["a", "", "b"], ["a", "", "b", "", "a", "c"]) == ["a", "c"]
    base = b"# L\n\n=========================================\n- a\n\nend\n"     # a marker look-alike
    assert conflict_hunks(base.replace(b"- a\n", b"- a\n- b\n"), base, base.replace(b"- a\n", b"- a\n- c\n")) == \
        [(["- b"], [], ["- c"])]
    assert conflict_hunks(base.replace(b"- a", b"- A"), base, base.replace(b"- a", b"- aa")) == \
        [(["- A"], ["- a"], ["- aa"])]


def test_an_insert_next_to_others_inserts_is_told_so_even_when_both_bumped_verified(env):
    """The store's conventions have agents bump `verified` with every change, and others append to the log
    below; the conflict is only the two rows, so the refusal lists the other agent's row, not the log lines."""
    svc, ws = env["svc"], env["ws"]
    page = ("---\ntitle: Index\nverified: 2026-12-01\n---\n\n## Index\n\n| id | what |\n|---|---|\n| 1 | one |\n\n"
            "## Log\n\n- start\n")
    svc.t_create(OWNER, "ws", "notes/idx.md", page)
    r0 = rev(ws, "notes/idx.md")
    svc.t_edit(OWNER, "ws", "notes/idx.md", revision=r0, edits=[
        {"old": "verified: 2026-12-01", "new": "verified: 2026-12-12"},
        {"old": "| 1 | one |", "new": "| 1 | one |\n| 2 | two |"}])
    svc.t_edit(OWNER, "ws", "notes/idx.md", append="\n".join(f"- log {i}" for i in range(12)), heading="Log")
    with pytest.raises(StoreError) as e:
        svc.t_edit(AGENT, "ws", "notes/idx.md", revision=r0, edits=[
            {"old": "verified: 2026-12-01", "new": "verified: 2026-12-12"},
            {"old": "| 1 | one |", "new": "| 1 | one |\n| 2 | two, said differently |"}])
    msg = str(e.value)
    assert "others added lines at the same place" in msg and "They added: '| 2 | two |'." in msg, msg


def test_append_adds_lines_without_a_revision_and_never_conflicts(env):
    svc, ws = env["svc"], env["ws"]
    svc.t_create(OWNER, "ws", "notes/log.md", "# Log\n\n## Entries\n\n- one\n\n### Old\n\n- zero\n\n## Next\n\nx\n")
    errors = []

    def one(i):
        try:
            svc.t_edit(Identity(f"agent-{i}", "pytest"), "ws", "notes/log.md", append=f"- entry {i}")
        except StoreError as e:
            errors.append(str(e))
    threads = [threading.Thread(target=one, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    text = ws.read_raw("notes/log.md")[0]
    assert not errors and all(text.count(f"- entry {i}\n") == 1 for i in range(8))
    assert text.startswith("# Log") and text.index("x\n") < text.index("- entry") and text.endswith("\n")
    r = svc.t_edit(AGENT, "ws", "notes/log.md", append="- two", heading="Entries")     # after its sub-sections
    assert "- zero\n- two\n\n## Next" in ws.read_raw("notes/log.md")[0] and r["revision"]
    svc.t_edit(AGENT, "ws", "notes/log.md", append="\nA new paragraph.", heading="Next")
    assert "\nx\n- entry" in text and ws.read_raw("notes/log.md")[0].endswith("\n\nA new paragraph.\n")
    (env["seed"]).joinpath("notes").mkdir(exist_ok=True)
    push_owner_change(env, {"notes/crlf.md": "# Win\r\n\r\n- a\r\n"})
    svc.t_edit(AGENT, "ws", "notes/crlf.md", append="- b")
    assert (ws.path / "notes/crlf.md").read_bytes() == b"# Win\r\n\r\n- a\r\n- b\r\n"
    for bad in ({"old": "x", "new": "y"}, {"lines": "1-2"}, {"propose": True}):
        with pytest.raises(StoreError, match="append"):
            svc.t_edit(AGENT, "ws", "notes/log.md", append="- c", **bad)
    with pytest.raises(StoreError, match="no file"):
        svc.t_edit(AGENT, "ws", "notes/none.md", append="- c")
    with pytest.raises(StoreError, match="give the revision"):
        svc.t_edit(AGENT, "ws", "notes/log.md", "x", "y")


def test_append_with_a_revision_lists_what_others_added_since(env):
    """An agent reads a list, decides its entry is missing and appends; another agent added an equivalent entry in
    between. append never refuses, but given the revision it lists the lines added to the section since."""
    svc, ws = env["svc"], env["ws"]
    a2 = Identity("agent-2", "pytest")
    svc.t_create(OWNER, "ws", "notes/dup.md", "# D\n\n## Known\n\n- alpha\n\n## Other\n\ny\n")
    r0 = rev(ws, "notes/dup.md")
    r = svc.t_edit(AGENT, "ws", "notes/dup.md", append="- beta", heading="Known", revision=r0)
    assert r["added_since"] == [] and "check" not in r
    svc.t_edit(OWNER, "ws", "notes/dup.md", "y\n", "y2\n", rev(ws, "notes/dup.md"))   # another section: not listed
    r = svc.t_edit(a2, "ws", "notes/dup.md", append="- Beta, reworded", heading="Known", revision=r0)
    assert r["added_since"] == ["- beta"] and "remove yours with edit path='notes/dup.md' unappend=" in r["check"]
    assert r["similar"] == [] and "remove_mine_if_duplicate" not in r and r["append_id"] == f"{r['commit']}:7-7"
    assert r["check"].endswith("Otherwise do nothing.") and "Keep the earliest copy" in r["check"]
    svc.t_edit(a2, "ws", "notes/dup.md", unappend=r["append_id"])     # one word in common: the agent judges
    assert ws.read_raw("notes/dup.md")[0] == "# D\n\n## Known\n\n- alpha\n- beta\n\n## Other\n\ny2\n"
    r = svc.t_edit(a2, "ws", "notes/dup.md", append="- z", revision=r0)                 # no heading: the page
    assert r["added_since"] == ["- beta", "y2"] and r["similar"] == [] and "remove_mine_if_duplicate" not in r
    assert "none shares an identifier" in r["check"] and r["check"].endswith("Otherwise do nothing.")
    r = svc.t_edit(a2, "ws", "notes/dup.md", append="- q", revision="1" * 40)
    assert "added_since" not in r and "can't be listed" in r["added_since_unknown"]
    me = dataclasses.replace(AGENT, run=svc.resolve_run("dups", AGENT))
    r1 = rev(ws, "notes/dup.md")
    svc.t_edit(me, "ws", "notes/dup.md", append="- m1", heading="Known", revision=r1)
    assert svc.t_edit(me, "ws", "notes/dup.md", append="- m2", heading="Known", revision=r1)["added_since"] == []
    svc.t_create(OWNER, "ws", "notes/many.md", "# M\n\n- start\n")
    rm = rev(ws, "notes/many.md")
    svc.t_edit(OWNER, "ws", "notes/many.md", append="\n".join(f"- n{i}" for i in range(25)))
    r = svc.t_edit(AGENT, "ws", "notes/many.md", append="- mine", revision=rm)
    assert r["added_since"] == [f"- n{i}" for i in range(5, 25)] and r["added_since_more"] == 5
    svc.t_create(OWNER, "ws", "notes/new-sec.md", "# N\n\n- a\n")                      # section added since
    rn = rev(ws, "notes/new-sec.md")
    svc.t_edit(OWNER, "ws", "notes/new-sec.md", append="\n## Later\n\n- l1")
    assert svc.t_edit(AGENT, "ws", "notes/new-sec.md", append="- l2", heading="Later",
                      revision=rn)["added_since"] == ["- l1"]


def test_unappend_removes_exactly_the_appended_lines_wherever_they_now_sit(env):
    """Round 11: removing an appended line by old/new was refused 12 times for touching lines others added or
    removed next to it. unappend follows the line (git blame) and needs no revision."""
    svc, ws = env["svc"], env["ws"]
    a2, a3 = Identity("agent-2", "pytest"), Identity("agent-3", "pytest")
    svc.t_create(OWNER, "ws", "notes/rep.md", "# R\n\n## List\n\n- a\n\n## Next\n\nx\n")
    r0 = rev(ws, "notes/rep.md")
    svc.t_edit(OWNER, "ws", "notes/rep.md", append="- same", heading="List")
    r = svc.t_edit(AGENT, "ws", "notes/rep.md", append="- same", heading="List", revision=r0)
    assert r["added_since"] == ["- same"] and r["similar"] == ["- same"]
    svc.t_edit(a2, "ws", "notes/rep.md", append="- after", heading="List")           # right next to it
    svc.t_edit(a3, "ws", "notes/rep.md", "- a\n", "- a\n- first\n", rev(ws, "notes/rep.md"))   # shifts it down
    assert f"edit path='notes/rep.md' unappend='{r['append_id']}'" in r["check"]
    with pytest.raises(StoreError, match="appended by agent-test, not you; unappend removes only your own"):
        svc.t_edit(a2, "ws", "notes/rep.md", unappend=r["append_id"])              # someone else's append
    u = svc.t_edit(AGENT, "ws", None, unappend=r["append_id"])     # no path: the page the append went to
    assert u["removed"] == 1 and u["commit"] and u["path"] == "notes/rep.md"
    assert ws.read_raw("notes/rep.md")[0] == "# R\n\n## List\n\n- a\n- first\n- same\n- after\n\n## Next\n\nx\n"
    again = svc.t_edit(AGENT, "ws", "notes/rep.md", unappend=r["append_id"])
    assert again["removed"] == 0 and again["unchanged"].startswith("already removed by agent-test (commit ")
    p = svc.t_edit(OWNER, "ws", "notes/rep.md", append="- para", heading="List")
    svc.t_edit(a2, "ws", "notes/rep.md", "- para", "- para (edited)", p["revision"])
    with pytest.raises(StoreError, match=r"your appended line was changed by agent-2 \(commit .{12}\), so it wasn't"):
        svc.t_edit(OWNER, "ws", "notes/rep.md", unappend=p["append_id"])
    with pytest.raises(StoreError, match="is not lines an append added"):
        svc.t_edit(OWNER, "ws", "notes/rep.md", unappend=f"{p['commit']}:1-1")
    created = svc.t_create(OWNER, "ws", "notes/made.md", "# M\n\n- a\n")             # not an append: refused
    with pytest.raises(StoreError, match="is not an append: give the append_id"):
        svc.t_edit(OWNER, "ws", "notes/made.md", unappend=f"{created['commit']}:3-3")
    for bad in ("nope", "abc:0-1", "abcdef1:3-2"):
        with pytest.raises(StoreError, match="unappend takes the append_id"):
            svc.t_edit(OWNER, "ws", "notes/rep.md", unappend=bad)
    with pytest.raises(StoreError, match="unappend removes"):
        svc.t_edit(OWNER, "ws", "notes/rep.md", "a", "b", unappend=p["append_id"])
    svc.t_create(OWNER, "ws", "notes/rep2.md", "# R\n\nText.\n")                     # a paragraph break too
    q = svc.t_edit(AGENT, "ws", "notes/rep2.md", append="\nSame.\nTwo.")
    assert q["append_id"].endswith(":4-6")
    svc.t_edit(OWNER, "ws", "notes/rep2.md", append="\nLater.")
    svc.t_edit(AGENT, "ws", "notes/rep2.md", unappend=q["append_id"])
    assert ws.read_raw("notes/rep2.md")[0] == "# R\n\nText.\n\nLater.\n"
    svc.t_create(OWNER, "ws", "notes/para.md", "# P\n\nText.\n")                      # paragraph, then edited:
    q = svc.t_edit(AGENT, "ws", "notes/para.md", append="\nMine.")                    # its blank line is not
    svc.t_edit(OWNER, "ws", "notes/para.md", "Mine.", "Mine, edited.", q["revision"])   # removed on its own
    with pytest.raises(StoreError, match="was changed by owner"):
        svc.t_edit(AGENT, "ws", "notes/para.md", unappend=q["append_id"])
    assert ws.read_raw("notes/para.md")[0] == "# P\n\nText.\n\nMine, edited.\n"
    svc.t_create(OWNER, "ws", "notes/para2.md", "# P\n\nText.\n")                     # paragraph, then removed
    q = svc.t_edit(AGENT, "ws", "notes/para2.md", append="\nMine.")
    svc.t_edit(OWNER, "ws", "notes/para2.md", "\nMine.\n", "", q["revision"], remove_others=True)
    assert svc.t_edit(AGENT, "ws", "notes/para2.md", unappend=q["append_id"])["unchanged"].startswith(
        "already removed by owner")


@pytest.mark.parametrize("read", [True, False], ids=["read", "no-read"])
@pytest.mark.parametrize("same, order", [(False, 1), (True, 1), (True, -1)])
def test_four_agents_filing_one_item_keep_exactly_the_earliest_copy(env, same, order, read):
    """Round 11: with 4 agents racing on one item, following `check` leaves the first copy and only it, also when
    the copies are identical (blame must still tell them apart). With or without having read the page."""
    svc, ws = env["svc"], env["ws"]
    svc.t_create(OWNER, "ws", "notes/idx.md", "# Index\n\n| id | what |\n|---|---|\n| ABC0000001 | old |\n")
    r0 = rev(ws, "notes/idx.md")
    results = {}

    def one(i):
        results[i] = svc.t_edit(Identity(f"agent-{i}", "pytest"), "ws", "notes/idx.md",
                                append="| ABC0012345 | filed |" if same else f"| ABC0012345 | filed by {i} |",
                                revision=r0 if read else None)
    threads = [threading.Thread(target=one, args=(i,)) for i in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    first = [i for i, r in results.items() if not (r["added_since"] if read else r.get("similar"))]
    assert len(first) == 1 and "remove_mine_if_duplicate" not in results[first[0]]
    for i, r in sorted(results.items(), key=lambda kv: order * int(kv[1]["append_id"].split("-")[-1])):
        if r.get("remove_mine_if_duplicate"):
            svc.t_edit(Identity(f"agent-{i}", "pytest"), "ws", "notes/idx.md", unappend=r["remove_mine_if_duplicate"])
    rows = [x for x in ws.read_raw("notes/idx.md")[0].splitlines() if "ABC0012345" in x]
    assert rows == ["| ABC0012345 | filed |" if same else f"| ABC0012345 | filed by {first[0]} |"]


def test_similar_lines_hint():
    from workspace.store import similar_lines
    assert similar_lines(["| INC0901102 | disk full on nas |"], ["| inc0901102 | NAS disk |", "| INC0901103 | x |"]) \
        == ["| inc0901102 | NAS disk |"]
    assert similar_lines(["- see [runbook](ops/backup.md)"], ["- [Backups](ops/backup.md) done"]) == \
        ["- [Backups](ops/backup.md) done"]
    assert similar_lines(["- restart the traefik ingress after cert renewal"],
                         ["- after cert renewal restart traefik", "- renew the cert"]) == \
        ["- after cert renewal restart traefik"]
    assert similar_lines(["- unique row about printers"], ["- the backup job ran", "- 2026-12-13 done"]) == []
    assert similar_lines(["- Same"], ["- same", "- other"]) == ["- same"]
    # Round 15: no "actor" rule. Whether lines are separate entries is the page's call (a log page gets no
    # `similar` at all); elsewhere a shared identifier is a likely duplicate, whatever word follows a date.
    assert similar_lines(["- 2026-12-12: TX ack mailbox stalls after token rotation (ITEM-2)"],
                         ["- 2026-12-12: Texas ack mailbox stalls after token rotation (ITEM-2)"]) != []
    for a, b in (("- X stalls when the token rotates (ITEM-2, x509 renewal).",                       # round 14
                  "- X stalls when the token rotates (ITEM-2, see R273)."),
                 ("- X stalls when the token rotates (ITEM-1, by A1).", "- X stalls when the token rotates (ITEM-1, by A2)."),
                 ("| 2026-12-12 | ITEM-2 | Summary |", "| 2026-12-13 | ITEM-2 | Other words |")):
        assert similar_lines([a], [b]) == [b], (a, b)
    assert similar_lines(["| 2026-12-12 | ITEM-2 | Summary |"], ["| 2026-12-12 | ITEM-3 | Summary |"]) == []
    assert similar_lines(["| ABC0012345 | filed by 2 |"], ["| ABC0012345 | filed by 1 |"]) == \
        ["| ABC0012345 | filed by 1 |"]
    assert similar_lines(["| ABC0000007 | open | platform team | 2026-12-13 |"],          # other item, same words
                         ["| ABC0000009 | open | platform team | 2026-12-13 |"]) == []


def test_log_lines_are_never_offered_as_duplicates(env):
    """Round 13: log lines naming the same item are separate events; `similar` sent agents to unappend them.
    Round 14: a log is decided by the page (type, name, store.yaml `logs`), never by a line starting with a date."""
    svc, ws = env["svc"], env["ws"]
    push_owner_change(env, {"store.yaml": WS_YAML + "logs: ['notes/journal/*']\n"})
    for path, page, line in (
            ("notes/events.md", "---\ntype: log\n---\n# Events\n\n- start\n", "- {a} filed ITEM-2"),
            ("notes/board-log.md", "# Board log\n\n- start\n", "- {a} filed ITEM-2"),
            ("notes/journal/dec.md", "# December\n\n- start\n", "- {a} filed ITEM-2")):
        svc.t_create(OWNER, "ws", path, page)
        r0 = rev(ws, path)
        svc.t_edit(Identity("agent-3", "pytest"), "ws", path, append=line.format(a="A3"), revision=r0)
        r = svc.t_edit(Identity("agent-4", "pytest"), "ws", path, append=line.format(a="A3"), revision=r0)
        assert r["added_since"] and "similar" not in r and "remove_mine_if_duplicate" not in r, (path, r)
        assert r["check"].startswith("this is a log: each line is its own entry") and "Never remove yours" in r["check"]


def test_dated_rows_and_bullets_on_other_pages_are_not_log_lines(env):
    """Round 14: an index whose table starts with a Date column, and dated bullets on a concept page, got the log
    check, so a second filer's duplicate row was kept."""
    svc, ws = env["svc"], env["ws"]
    for path, page, a, b in (
            ("notes/index.md", "---\ntype: index\n---\n# Index\n\n| Date | Item | Summary | Page |\n|---|---|---|---|\n",
             "| 2026-12-12 | ITEM-2 | Token stall | [page](items/item-2.md) |",
             "| 2026-12-13 | ITEM-2 | Stalls on token rotation | [page](items/item-2.md) |"),
            ("notes/concept.md", "# Concept\n\n## Gotchas\n\n- start\n",
             "- 2026-12-12 X stalls when the token rotates (ITEM-2).",
             "- 2026-12-12 X stalls when the token rotates (ITEM-2, see R273).")):
        svc.t_create(OWNER, "ws", path, page)
        r0 = rev(ws, path)
        svc.t_edit(Identity("agent-3", "pytest"), "ws", path, append=a, revision=r0)
        r = svc.t_edit(Identity("agent-4", "pytest"), "ws", path, append=b, revision=r0)
        assert r["similar"] == [a] and r["remove_mine_if_duplicate"] == r["append_id"], (path, r)
        assert not r["check"].startswith("this is a log"), r["check"]


def test_deleting_lines_others_just_appended_is_refused(env, monkeypatch):
    """Round 13: an agent that never appended a row tried to delete others' duplicate rows with old/new."""
    svc, ws = env["svc"], env["ws"]
    a2 = Identity("agent-2", "pytest")
    svc.t_create(OWNER, "ws", "notes/rows.md", "# Rows\n\n- old\n")
    svc.t_edit(a2, "ws", "notes/rows.md", append="- theirs")
    mine = svc.t_edit(AGENT, "ws", "notes/rows.md", append="- mine")
    with pytest.raises(StoreError, match=r"deletes lines other agents just appended: '- theirs' \(by agent-2, \d+ s "
                                         r"ago\)\. If one is a duplicate, its author removes it"):
        svc.t_edit(AGENT, "ws", "notes/rows.md", "- theirs\n", "", mine["revision"])
    svc.t_edit(AGENT, "ws", "notes/rows.md", "- theirs", "- theirs (checked)", mine["revision"])   # changing: fine
    r = svc.t_edit(AGENT, "ws", "notes/rows.md", "- mine\n", "", rev(ws, "notes/rows.md"))       # own: fine
    svc.t_edit(AGENT, "ws", "notes/rows.md", "- old\n", "", r["revision"])                      # not appended
    svc.t_edit(a2, "ws", "notes/rows.md", append="- again")
    svc.t_edit(OWNER, "ws", "notes/rows.md", "- again\n", "", rev(ws, "notes/rows.md"), remove_others=True)
    svc.t_edit(a2, "ws", "notes/rows.md", append="- ITEM-7 theirs")                           # round 14: merging
    svc.t_edit(AGENT, "ws", "notes/rows.md", append="- ITEM-7 mine")                          # theirs into yours
    with pytest.raises(StoreError, match=r"'- ITEM-7 theirs' \(by agent-2"):
        svc.t_edit(AGENT, "ws", "notes/rows.md", "- ITEM-7 theirs\n- ITEM-7 mine", "- ITEM-7 theirs and mine",
                   rev(ws, "notes/rows.md"))
    svc.t_edit(a2, "ws", "notes/rows.md", append="| ITEM-5 | Fifth row text |")             # round 15: a table
    with pytest.raises(StoreError, match=r"'\| ITEM-5 \| Fifth row text \|' \(by agent-2"):  # row replaced by
        svc.t_edit(AGENT, "ws", "notes/rows.md", "| ITEM-5 | Fifth row text |",                # another row
                   "| ITEM-9 | Something else |", rev(ws, "notes/rows.md"))
    svc.t_edit(AGENT, "ws", "notes/rows.md", "| ITEM-5 | Fifth row text |", "| ITEM-5 | Fifth row, fixed |",
               rev(ws, "notes/rows.md"))                                               # same row, edited: fine
    svc.t_edit(AGENT, "ws", "notes/rows.md", "| ITEM-5 | Fifth row, fixed |\n", "", rev(ws, "notes/rows.md"),
               remove_others=True)
    with pytest.raises(StoreError, match=r"'- ITEM-7 theirs' \(by agent-2"):                 # or replacing it
        svc.t_edit(AGENT, "ws", "notes/rows.md", "- ITEM-7 theirs", "- something else entirely",
                   rev(ws, "notes/rows.md"))
    svc.t_edit(AGENT, "ws", "notes/rows.md", "- ITEM-7 theirs", "- ITEM-7 theirs, confirmed",   # changing: fine
               rev(ws, "notes/rows.md"))
    svc.t_create(OWNER, "ws", "notes/shared.md", "# Shared\n\n- a\n")                       # deleting the page
    svc.t_edit(a2, "ws", "notes/shared.md", append="- fresh")
    with pytest.raises(StoreError, match=r"holds lines other agents just appended: '- fresh' \(by agent-2"):
        svc.t_delete(AGENT, "ws", "notes/shared.md", rev(ws, "notes/shared.md"))
    svc.t_delete(OWNER, "ws", "notes/shared.md", rev(ws, "notes/shared.md"), remove_others=True)
    svc.t_edit(a2, "ws", "notes/rows.md", append="- later")
    monkeypatch.setattr(type(ws), "FRESH_APPEND_SECONDS", 0)                                  # older than the window
    svc.t_edit(AGENT, "ws", "notes/rows.md", "- later\n", "", rev(ws, "notes/rows.md"))
    assert ws.read_raw("notes/rows.md")[0] == "# Rows\n\n- theirs (checked)\n- ITEM-7 theirs, confirmed\n- ITEM-7 mine\n"


def test_a_write_without_a_path_is_refused_clearly(env):
    svc = env["svc"]
    for call in (lambda: svc.t_edit(AGENT, "ws", None, "a", "b", "0" * 40),
                 lambda: svc.t_edit(AGENT, "ws", None, append="- x")):
        with pytest.raises(StoreError, match="give the path of the page"):
            call()


def test_an_edit_others_already_made_says_so_instead_of_no_change(env):
    svc, ws = env["svc"], env["ws"]
    svc.t_create(OWNER, "ws", "notes/gone.md", "# G\n\n- a\n- dup\n- b\n")
    r0 = rev(ws, "notes/gone.md")
    svc.t_edit(Identity("agent-2", "pytest"), "ws", "notes/gone.md", "- dup\n", "", r0)
    r = svc.t_edit(AGENT, "ws", "notes/gone.md", "- dup\n", "", r0)
    assert r["unchanged"] == "already removed (by agent-2); nothing to do" and r["commit"] is None


def test_a_blank_line_between_list_items_or_table_rows_is_dropped_when_appending():
    from workspace.store import append_text
    page = ("# B\n\n## List\n\n- a\n\n## Num\n\n1. a\n\n## Table\n\n| k | v |\n|---|---|\n| a | 1 |\n\n"
            "## Prose\n\nText.\n\n## Mixed\n\n- a\n")
    page = append_text(page, "\n- b", "List")
    page = append_text(page, "\n2. b", "Num")
    page = append_text(page, "\n| b | 2 |", "Table")
    page = append_text(page, "\n- a list after prose", "Prose")
    page = append_text(page, "\nA paragraph after the list.", "Mixed")
    assert page == ("# B\n\n## List\n\n- a\n- b\n\n## Num\n\n1. a\n2. b\n\n## Table\n\n| k | v |\n|---|---|\n"
                    "| a | 1 |\n| b | 2 |\n\n## Prose\n\nText.\n\n- a list after prose\n\n## Mixed\n\n- a\n\n"
                    "A paragraph after the list.\n")
    assert append_text("# W\r\n\r\n- a\r\n", "\n- b") == "# W\r\n\r\n- a\r\n- b\r\n"


def test_reads_do_not_wait_for_a_write_in_progress(env):
    """A write holds the store lock through its fetch and push; a read serves the last pushed commit meanwhile,
    and sees a write as soon as it returns."""
    svc, ws = env["svc"], env["ws"]
    r = svc.t_edit(AGENT, "ws", "notes/mqtt.md", "Mosquitto", "Mosquitto 2", rev(ws, "notes/mqtt.md"))
    got = svc.t_read(AGENT, "ws", "notes/mqtt.md")
    assert got["revision"] == r["revision"] and "Mosquitto 2" in got["text"]
    held, release = threading.Event(), threading.Event()

    def writer():
        with ws.lock:
            (ws.path / "notes/mqtt.md").write_text("half-written\n")      # what a write's tree looks like mid-way
            held.set()
            release.wait(10)
            ws.git("checkout", "--", "notes/mqtt.md")
    t = threading.Thread(target=writer)
    t.start()
    held.wait(5)
    t0 = time.monotonic()
    got = svc.t_read(AGENT, "ws", "notes/mqtt.md", heading="Status")
    assert time.monotonic() - t0 < 2 and got["revision"] == r["revision"] and "half-written" not in got["text"]
    with pytest.raises(StoreError, match="no file"):
        svc.t_read(AGENT, "ws", "notes/nothing.md")
    release.set()
    t.join()


def test_a_write_pushes_without_fetching_first(env, monkeypatch):
    import workspace.store as st
    svc, ws = env["svc"], env["ws"]
    calls, real = [], st.subprocess.run
    def spy(cmd, *a, **kw):
        calls.extend(x for x in ("fetch", "push") if x in cmd)
        return real(cmd, *a, **kw)
    monkeypatch.setattr(st.subprocess, "run", spy)
    svc.t_edit(AGENT, "ws", "notes/mqtt.md", "Mosquitto", "Mosquitto 2", rev(ws, "notes/mqtt.md"))
    svc.t_create(AGENT, "ws", "notes/fresh.md", "# Fresh\n")
    svc.t_edit(AGENT, "ws", "notes/fresh.md", append="more")
    assert calls == ["push", "push", "push"]


def test_a_missing_page_suggests_the_path_meant_and_says_when_it_last_synced(env):
    svc, ws = env["svc"], env["ws"]
    with pytest.raises(StoreError, match=r"Did you mean 'notes/mqtt.md'"):
        svc.t_edit(AGENT, "ws", "MQTT.md", "a", "b", "0" * 40)
    with pytest.raises(StoreError, match=r"no file 'notes/zzz.md' in store ws$"):     # only this instance writes
        svc.t_read(AGENT, "ws", "notes/zzz.md")
    svc.t_create(AGENT, "ws", "notes/own.md", "# Own\n")
    svc.sync_all()
    with pytest.raises(StoreError, match=r"in store ws$"):                            # its own writes don't count
        svc.t_read(AGENT, "ws", "notes/zzz.md")
    (ws.path / "notes/unpushed.md").write_text("x\n")          # a commit whose push failed, then a sync
    ws.git("add", "-A")
    ws.git("-c", "user.name=t", "-c", "user.email=t@x", "commit", "-q", "-m", "unpushed")
    ws.pull()
    assert not ws.others_writing
    push_owner_change(env, {"notes/other.md": "# Other\n"})                          # another writer
    with pytest.raises(StoreError, match=r"no file 'notes/zzz.md' in store ws \(this instance last synced from "
                                         r"the remote \d+ s ago"):
        svc.t_read(AGENT, "ws", "notes/zzz.md")
    with pytest.raises(StoreError, match=r"no file 'a2.md' in store docs$"):           # no remote: no sync
        svc.t_read(AGENT, "docs", "a2.md")


def test_a_read_of_a_path_without_its_folder_serves_the_one_page_it_names(env):
    svc, ws = env["svc"], env["ws"]
    r = svc.t_read(AGENT, "ws", "traefik.md")
    assert r["path"] == "notes/traefik.md" and r["resolved_from"] == "traefik.md" and "full path" in r["note"]
    full = svc.t_read(AGENT, "ws", "notes/traefik.md")
    assert {k: v for k, v in r.items() if k not in ("resolved_from", "note")} == full
    with pytest.raises(StoreError, match=r"Did you mean 'notes/traefik.md'"):          # writes are not resolved
        svc.t_edit(AGENT, "ws", "traefik.md", "a", "b", r["revision"])
    svc.t_create(OWNER, "ws", "team/traefik.md", "# Another\n")
    with pytest.raises(StoreError, match=r"Did you mean 'notes/traefik.md' or 'team/traefik.md'"):
        svc.t_read(AGENT, "ws", "traefik.md")                                       # two candidates: refused
    with pytest.raises(StoreError, match=r"Did you mean 'notes/mqtt.md'"):             # same name, other folder
        svc.t_read(AGENT, "ws", "other/mqtt.md")
    assert svc.t_read(AGENT, "docs", "a.md")["path"] == "a.md"                       # no resolution when it exists


def test_own_run_may_edit_from_a_revision_it_made_stale(env):
    """Agents send several edits to one page at once; the second carries the revision the first made stale."""
    svc, ws = env["svc"], env["ws"]
    me = Identity("agent-test", "claude-code", run="tidy~aaaaaa")
    r0 = rev(ws, "notes/traefik.md")
    svc.t_edit(me, "ws", "notes/traefik.md", "host-a", "host-b", r0)
    svc.t_edit(me, "ws", "notes/traefik.md", "docker restart", "docker compose restart", r0)   # same r0
    text = ws.read_raw("notes/traefik.md")[0]
    assert "host-b" in text and "docker compose restart" in text
    with pytest.raises(StoreError, match="found 0 times"):              # old text must still match
        svc.t_edit(me, "ws", "notes/traefik.md", "host-a", "x", r0)
    with pytest.raises(StoreError, match="changed since"):              # no run: an overlap is refused
        svc.t_edit(dataclasses.replace(me, run=""), "ws", "notes/traefik.md", "Running on host-a", "On host-a", r0)
    svc.t_edit(OWNER, "ws", "notes/traefik.md", "Renewal fails", "It fails", rev(ws, "notes/traefik.md"))
    with pytest.raises(StoreError, match=r"changed by owner"):           # someone else in between, same line
        svc.t_edit(me, "ws", "notes/traefik.md", "Renewal fails", "Fails", r0)


def test_edits_apply_together_or_not_at_all(env):
    svc, ws = env["svc"], env["ws"]
    p, r0 = "notes/traefik.md", rev(ws, "notes/traefik.md")
    before = ws.head()
    with pytest.raises(StoreError, match=r"edit 2 of 2: old text found 0 times.*Nothing was saved"):
        svc.t_edit(AGENT, "ws", p, edits=[{"old": "host-a", "new": "host-b"}, {"old": "nope", "new": "x"}],
                   revision=r0)
    assert ws.head() == before
    r = svc.t_edit(AGENT, "ws", p, revision=r0, edits=[
        {"old": "host-a", "new": "host-b"},
        {"old": "Renewal", "new": "Renew", "heading": "Gotchas"},
        {"old": "host-b", "new": "apps-2"}])                    # each sees the text the previous left
    text = ws.read_raw(p)[0]
    assert "apps-2" in text and "Renew fails" in text and "Renewal is automatic" in text
    assert ws.head().startswith(r["commit"])
    assert len(remote_log(env["bare"], "%H")) == 2                      # seed + one commit
    with pytest.raises(StoreError, match="not both"):
        svc.t_edit(AGENT, "ws", p, "a", "b", rev(ws, p), edits=[{"old": "a", "new": "b"}])
    with pytest.raises(StoreError, match="give old and new"):
        svc.t_edit(AGENT, "ws", p, "a", None, rev(ws, p))


def test_match_must_be_unique_heading_narrows(env):
    svc, ws = env["svc"], env["ws"]
    r0 = rev(ws, "notes/traefik.md")
    with pytest.raises(StoreError, match="found 3 times"):
        svc.t_edit(AGENT, "ws", "notes/traefik.md", "Renewal", "Renew", r0)
    with pytest.raises(StoreError, match="found 0 times"):
        svc.t_edit(AGENT, "ws", "notes/traefik.md", "nothing like this", "x", r0)
    svc.t_edit(AGENT, "ws", "notes/traefik.md", "Renewal", "Renew", r0, heading="Gotchas")
    text = ws.read_raw("notes/traefik.md")[0]
    assert "Renew fails if port 80" in text and "Renewal is automatic" in text


def test_lines_scope_edits_one_of_two_identical_blocks(env):
    svc, ws = env["svc"], env["ws"]
    twin = "# Hosts\n\n## Backup\n\nRuns nightly.\n\n## Backup\n\nRuns nightly.\n"
    svc.t_create(AGENT, "ws", "notes/twin.md", twin)
    r0 = rev(ws, "notes/twin.md")
    with pytest.raises(StoreError, match="appears 2 times, at lines 3, 7; give lines="):
        svc.t_edit(AGENT, "ws", "notes/twin.md", "Runs nightly.", "Runs hourly.", r0, heading="Backup")
    with pytest.raises(StoreError, match="found 2 times in the file.*lines="):
        svc.t_edit(AGENT, "ws", "notes/twin.md", "Runs nightly.", "Runs hourly.", r0)
    with pytest.raises(StoreError, match="found 0 times in lines 3-5"):
        svc.t_edit(AGENT, "ws", "notes/twin.md", "Runs hourly.", "x", r0, lines="3-5")
    for bad in ("x", "9-3", "40-", "-"):
        with pytest.raises(StoreError):
            svc.t_edit(AGENT, "ws", "notes/twin.md", "Runs nightly.", "x", r0, lines=bad)
    svc.t_edit(AGENT, "ws", "notes/twin.md", "Runs nightly.", "Runs hourly.", r0, lines="7-")
    assert ws.read_raw("notes/twin.md")[0] == twin.replace("Runs nightly.\n", "Runs hourly.\n").replace(
        "Runs hourly.", "Runs nightly.", 1)
    r1 = rev(ws, "notes/twin.md")
    svc.t_edit(AGENT, "ws", "notes/twin.md", "## Backup\n\nRuns nightly.", "## Backup\n\nRuns daily.", r1,
               lines="-5")                                                   # '-5': the first five lines
    assert ws.read_raw("notes/twin.md")[0] == "# Hosts\n\n## Backup\n\nRuns daily.\n\n## Backup\n\nRuns hourly.\n"


def test_heading_with_lines_means_lines_within_the_section(env):
    svc, ws = env["svc"], env["ws"]
    r = svc.t_read(AGENT, "ws", "notes/traefik.md", heading="Runbooks", lines="1-14")
    assert r["lines"] == "12-14" and "Restart with" in r["text"]
    with pytest.raises(StoreError, match="outside section"):
        svc.t_read(AGENT, "ws", "notes/traefik.md", heading="Gotchas", lines="1-5")
    svc.t_edit(AGENT, "ws", "notes/traefik.md", "Renewal is", "Renew is", rev(ws, "notes/traefik.md"),
               heading="Runbooks", lines="17-18")
    assert "Renew is automatic" in ws.read_raw("notes/traefik.md")[0]


def test_protected_pages_and_mirrors_refuse_every_caller(env):
    svc, ws = env["svc"], env["ws"]
    r0 = rev(ws, "handbook/rules.md")
    for who in (AGENT, OWNER, SOMEONE):
        with pytest.raises(StoreError, match="protected in store ws: it changes only by a reviewed pull request"):
            svc.t_edit(who, "ws", "handbook/rules.md", "may not", "may", r0)
    with pytest.raises(StoreError, match="protected"):
        svc.t_create(AGENT, "ws", "handbook/new.md", "x")
    with pytest.raises(StoreError, match="protected"):
        svc.t_delete(AGENT, "ws", "handbook/rules.md", r0)
    with pytest.raises(StoreError, match=r"mirror \(kind: mirror in store.yaml\); mirrors are written only by their sync job"):
        svc.t_create(AGENT, "docs", "b.md", "x")
    # an owner's change to a protected page can't be undone through the service either
    push_owner_change(env, {"handbook/rules.md": "# Rules\n\nAgents must not loosen these.\n"})
    owner_commit = ws.head()[:12]
    with pytest.raises(StoreError, match="would change protected files"):
        svc.t_revert(AGENT, "ws", commit=owner_commit)
    assert "must not" in ws.read_raw("handbook/rules.md")[0]
    st = {s["store"]: s for s in svc.t_stores(AGENT)}
    assert st["ws"]["protected"] == ["handbook/"] and st["ws"]["writable"] and not st["docs"]["writable"]


def git_bare(bare, *a):
    return subprocess.run(["git", "--git-dir", str(bare), *a], capture_output=True, text=True).stdout.strip()


def test_propose_changes_protected_pages_by_pull_request(env):
    svc, ws, bare = env["svc"], env["ws"], env["bare"]
    r0, main0 = rev(ws, "handbook/rules.md"), ws.head()
    with pytest.raises(StoreError, match="propose=true"):
        svc.t_edit(AGENT, "ws", "handbook/rules.md", "may not", "must never", r0)
    who = dataclasses.replace(AGENT, run="hb~abc123")
    r = svc.t_edit(who, "ws", "handbook/rules.md", "may not", "must never", r0, propose=True)
    assert r["proposed"] and not r["applied"] and r["branch"] == "propose/hb-abc123" and "Not applied" in r["note"]
    assert "open_pull_request" not in r and "pull_request" not in r          # a local remote has no web page
    # the store's branch is untouched; the proposal is a pushed branch, attributed like any write
    assert ws.head() == main0 == git_bare(bare, "rev-parse", "main") and "may not" in ws.read_raw("handbook/rules.md")[0]
    assert "must never" in git_bare(bare, "show", "propose/hb-abc123:handbook/rules.md")
    assert git_bare(bare, "log", "-1", "--format=%an|%(trailers:key=Run,valueonly,separator=%x2c)|%s", "propose/hb-abc123") == \
        "agent-test|hb~abc123|Propose: Edit handbook/rules.md"
    # later proposals in the run stack on the same branch; a revision read from the branch is accepted
    svc.t_create(who, "ws", "handbook/new.md", "# New rule\n", propose=True)
    svc.t_edit(who, "ws", "handbook/rules.md", "must never", "must not ever", r["revision"], propose=True)
    assert git_bare(bare, "rev-list", "--count", "main..propose/hb-abc123") == "3"
    assert git_bare(bare, "show", "propose/hb-abc123:handbook/new.md") == "# New rule"
    with pytest.raises(StoreError, match="already exists on the proposal branch"):
        svc.t_create(who, "ws", "handbook/new.md", "# Again\n", propose=True)
    with pytest.raises(StoreError, match="changed since you read it"):
        svc.t_edit(who, "ws", "handbook/rules.md", "Rules", "Rulez", "0" * 40, propose=True)
    with pytest.raises(StoreError, match="secret"):
        svc.t_edit(who, "ws", "handbook/rules.md", "# Rules", "# Rules\n\napi_key = 'sk-ant-api03-" + "x" * 90 + "'",
                   r0, propose=True)
    with pytest.raises(StoreError, match="mirror"):
        svc.t_create(who, "docs", "b.md", "x", propose=True)
    # any page may be proposed, not only protected ones; without a run each proposal gets its own branch
    a = svc.t_delete(SOMEONE, "ws", "notes/mqtt.md", rev(ws, "notes/mqtt.md"), propose=True)
    b = svc.t_edit(SOMEONE, "ws", "notes/traefik.md", "host-a", "host-c", rev(ws, "notes/traefik.md"),
                   propose=True)
    assert a["branch"] != b["branch"] and a["branch"].startswith("propose/someone-")
    assert ws.read_raw("notes/mqtt.md") and git_bare(bare, "rev-parse", "main") == main0


def test_propose_opens_the_pull_request_or_links_to_it(env):
    ws, calls = env["ws"], []
    ws.open_pr = lambda head, base, title, body: calls.append((head, base, title, body)) or "https://gh/o/r/pull/7"
    r = env["svc"].t_edit(dataclasses.replace(OWNER, run="fix~000001"), "ws", "handbook/rules.md", "may not",
                          "must not", rev(ws, "handbook/rules.md"), propose=True)
    assert r["pull_request"] == "https://gh/o/r/pull/7" and "open_pull_request" not in r
    assert calls[0][:3] == ("propose/fix-000001", "main", "Proposal: Edit handbook/rules.md") and "owner" in calls[0][3]
    for remote, web in [("ssh://git@ssh.github.com:443/acme/kb.git", "https://github.com/acme/kb"),
                        ("git@github.com:o/r.git", "https://github.com/o/r"),
                        ("https://ghes.example.com/knowledge/kw-a.git", "https://ghes.example.com/knowledge/kw-a"),
                        ("/srv/remote.git", None), ("file:///srv/r.git", None)]:
        assert Store("x", env["tmp"], remote).web_url() == web


def test_github_app_opens_one_pull_request_per_branch():
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from workspace.registry import GitHubApp
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    seen, prs = [], []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self): self._go()
        def do_POST(self): self._go()
        def _go(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null")
            seen.append((self.command, self.path.split("?")[0], self.headers["Authorization"], body))
            if self.path.endswith("/installation"):
                out = {"id": 5}
            elif self.path.endswith("/access_tokens"):
                out = {"token": "ghs_x", "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                                     time.gmtime(time.time() + 3600))}
            elif self.command == "GET":
                out = prs
            else:
                prs.append({"html_url": "https://ghes/o/r/pull/1"})
                out = prs[-1]
            data = json.dumps(out).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers()
            self.wfile.write(data)
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    app = GitHubApp("1", pem, f"http://127.0.0.1:{srv.server_port}")
    opener = app.pr_opener("https://ghes/o/r.git")
    assert opener("propose/a", "main", "T", "B") == opener("propose/a", "main", "T", "B") == "https://ghes/o/r/pull/1"
    pr_calls = [c for c in seen if "/pulls" in c[1]]
    assert [c[0] for c in pr_calls] == ["GET", "POST", "GET"] and all(c[2] == "Bearer ghs_x" for c in pr_calls)
    assert pr_calls[1][3] == {"title": "T", "head": "propose/a", "base": "main", "body": "B"}
    srv.shutdown()


def test_legacy_access_paths_still_protect_their_folders(env):
    push_owner_change(env, {"store.yaml": "name: ws\nkind: workspace\naccess:\n  read: [owner, agents]\n"
                                          "  write: [owner, agents]\n  paths:\n    ops/:\n      write: [owner]\n"})
    svc, ws = env["svc"], env["ws"]
    assert ws.protected_prefixes() == ["handbook/", "ops/"]
    with pytest.raises(StoreError, match="protected"):
        svc.t_create(OWNER, "ws", "ops/x.md", "# X\n")
    svc.t_create(SOMEONE, "ws", "notes/x.md", "# X\n")      # access lists no longer decide anything


def test_every_caller_sees_every_store(env):
    svc = env["svc"]
    assert [s["store"] for s in svc.t_stores(SOMEONE)] == ["ws", "docs"]
    assert svc.t_read(SOMEONE, "ws", "notes/mqtt.md")["text"]
    with pytest.raises(StoreError, match="bad path"):
        svc.t_read(AGENT, "ws", "../../etc/passwd.md")
    with pytest.raises(StoreError, match="no store 'nope'"):
        svc.t_read(AGENT, "nope", "a.md")


@needs_symlinks
def test_symlinks_are_never_followed_or_indexed(env, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOKEN=hunter2-zebrafish\n")
    m = env["mirror"]
    os.symlink(secret, m / "leak.md")
    os.symlink(tmp_path, m / "dir")                      # a folder link: dir/secret.md would escape too
    (tmp_path / "secret.md").write_text("# zebrafish\n")
    commit_all(m, "links")
    svc, docs = env["svc"], env["docs"]
    svc.sync_all()
    for p in ("leak.md", "dir/secret.md"):
        with pytest.raises(StoreError, match="symlink"):
            svc.t_read(AGENT, "docs", p)
    assert svc.t_search(AGENT, "zebrafish hunter2") == []
    assert [f["path"] for f in svc.t_list(AGENT, "docs")] == ["a.md"]
    # the service's own clones check symlinks out as plain files (core.symlinks=false)
    seed = env["seed"]
    sh("git", "pull", "-q", cwd=seed)
    os.symlink(secret, seed / "notes/leak.md")
    sh("git", "add", "-A", cwd=seed)
    sh("git", "commit", "-q", "-m", "link", cwd=seed)
    sh("git", "push", "-q", "origin", "main", cwd=seed)
    svc.sync_all()
    ws = env["ws"]
    assert not (ws.path / "notes/leak.md").is_symlink()
    assert "hunter2" not in (ws.path / "notes/leak.md").read_text()
    assert "notes/leak.md" not in ws.files()


def test_secrets_are_refused_on_write(env):
    svc, ws = env["svc"], env["ws"]
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    with pytest.raises(StoreError, match=r"looks like it holds a secret \(AWS access key\)"):
        svc.t_create(AGENT, "ws", "notes/aws.md", f"# AWS\n\nkey {key}\n")
    with pytest.raises(StoreError, match="private key"):
        svc.t_edit(AGENT, "ws", "notes/mqtt.md", "Mosquitto", "-----BEGIN OPENSSH PRIVATE KEY-----",
                   rev(ws, "notes/mqtt.md"))
    # a secret that is already on a page (pushed directly) doesn't block an unrelated edit
    push_owner_change(env, {"notes/old.md": f"# Old\n\nkey {key}\n\nStatus: fine.\n"})
    svc.t_edit(AGENT, "ws", "notes/old.md", "fine", "ok", rev(ws, "notes/old.md"))
    assert find_secrets("token: ${KUMA_TOKEN}\npassword: <in the vault at team/x/PASSWORD>\n") == []
    assert find_secrets("api_key = 9fQ2xLr7Tz8KpW3mN6bV1cY4") == ["assigned secret"]
    assert find_secrets("see https://user:" + "s3cretpass@db.example.com/x") == ["URL with a password"]
    assert find_secrets("ghp_" + "a" * 36) == ["GitHub token"]


@pytest.mark.parametrize("line", [
    "Server=sql01;Database=x;User Id=svc;Password=" + "Hunter2Hunter2!;",                       # ADO.NET
    "Data Source=tcp:sql01,1433;Initial Catalog=x;User ID=svc;Password=" + "'pa ss word';",
    "Driver={ODBC Driver 18 for SQL Server};Server=sql01;Uid=svc;Pwd=" + "{s3cr;et};",          # ODBC
    "conn = \"host=db01 port=5432 dbname=app user=svc password=" + "Hunter2pw\"",            # libpq keyword DSN
])
def test_connection_string_passwords_are_secrets(line):
    assert find_secrets(line) == ["connection string password"]


@pytest.mark.parametrize("line", [
    "Server=sql01;Database=x;User Id=svc;Password=<from vault>;",
    "Server=sql01;Uid=svc;Pwd=${DB_PWD};",
    "Server=sql01;Uid=svc;Pwd=DB_PASSWORD;",
    "host=db01 user=svc password=%PGPASSWORD%",
    "Server=sql01;Uid=svc;Pwd=****;",
    "Server=sql01;Uid=svc;Pwd=abc;",                                         # too short to be a real one
    "The password is rotated monthly; the server is sql01.",
    "Password=Hunter2Hunter2! but no server on this line",
])
def test_connection_string_placeholders_and_prose_are_not(line):
    assert find_secrets(line) == []


def test_store_secret_patterns(env):
    svc, ws = env["svc"], env["ws"]
    push_owner_change(env, {"store.yaml": WS_YAML + "secret_scan:\n  patterns: ['\\bACME-[0-9]{8}\\b', '(']\n"})
    with pytest.raises(StoreError, match=r"store pattern 1"):
        svc.t_create(AGENT, "ws", "notes/acme.md", "# Acme\n\nlicence ACME-12345678\n")
    with pytest.raises(StoreError, match=r"AWS access key"):                     # the built-in scan still runs
        svc.t_create(AGENT, "ws", "notes/aws.md", "# AWS\n\n" + "AKIA" + "ABCDEFGHIJKLMNOP\n")
    svc.t_create(AGENT, "ws", "notes/fine.md", "# Fine\n\nlicence ACME-1234\n")   # the bad pattern is skipped


@pytest.mark.parametrize("stderr,reason", [
    ("! [rejected] HEAD -> main (fetch first)\nerror: failed to push some refs", "race"),
    ("! [rejected] HEAD -> main (non-fast-forward)", "race"),
    ("fatal: detected dubious ownership in repository at '/kb/team.git'\nTo add an exception for this directory, "
     "call:\n\tgit config --global --add safe.directory /kb/team.git\nfatal: Could not read from remote repository.",
     "ownership"),
    ("git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.", "permission"),
    ("remote: Permission to org/kb.git denied to app.\nfatal: unable to access 'https://github.com/org/kb.git/': "
     "The requested URL returned error: 403", "permission"),
    ("remote: error: GH013: Repository rule violations found for refs/heads/main.", "permission"),
    ("! [remote rejected] HEAD -> main (pre-receive hook declined)", "permission"),
    ("fatal: unable to access 'https://git.example/kb.git/': Could not resolve host: git.example", "network"),
    ("ssh: connect to host github.com port 22: Connection timed out", "network"),
    ("error: something unexpected", "other"),
])
def test_push_failures_are_sorted(stderr, reason):
    from workspace.store import push_failure
    assert push_failure(stderr)[0] == reason


@pytest.mark.parametrize("stderr,cause", [
    ("error: cannot run hook\nfatal: detected dubious ownership in repository at '/kb/team.git'\nTo add an exception "
     "for this directory, call:\n\n\tgit config --global --add safe.directory /kb/team.git\nfatal: Could not read "
     "from remote repository.", "fatal: detected dubious ownership in repository at '/kb/team.git'"),
    ("remote: branch is protected\nTo /kb/team.git\n ! [remote rejected] HEAD -> main (pre-receive hook declined)\n"
     "error: failed to push some refs to '/kb/team.git'", "! [remote rejected] HEAD -> main (pre-receive hook declined)"),
    ("fatal: unable to access 'https://git.example/kb.git/': Failed to connect to git.example port 443   after 3 ms",
     "fatal: unable to access 'https://git.example/kb.git/': Failed to connect to git.example port 443 after 3 ms"),
])
def test_push_error_detail_is_gits_own_line(stderr, cause):
    from workspace.store import git_cause
    assert git_cause(stderr) == cause and "\n" not in git_cause(stderr)


def test_push_error_detail_prefers_the_servers_reason_and_cuts_at_a_word():
    from workspace.store import git_cause
    gh = ("remote: error: GH006: Protected branch update failed for refs/heads/main.\nremote: error: Changes must "
          "be made through a pull request.\nTo github.com:org/kb.git\n ! [remote rejected] main -> main (protected "
          "branch hook declined)\nerror: failed to push some refs to 'github.com:org/kb.git'")
    assert git_cause(gh) == "remote: error: GH006: Protected branch update failed for refs/heads/main."
    long = "fatal: " + " ".join(["unreachable"] * 40)
    cut = git_cause(long, limit=60)
    assert len(cut) <= 60 and cut.endswith("unreachable…") and cut.startswith("fatal: unreachable")


def test_push_failures_tell_the_agent_whether_to_retry(env):
    """Only a race is worth retrying; anything else is the operator's to fix, and /healthz says so."""
    svc, ws, bare = env["svc"], env["ws"], env["bare"]
    # race: another writer pushed since the service last fetched; the service fetches and writes again
    real_pull = ws.pull
    sh("git", "pull", "-q", "origin", "main", cwd=env["seed"])
    (env["seed"] / "notes/other.md").write_text("# Other\n")
    commit_all(env["seed"]); sh("git", "push", "-q", "origin", "main", cwd=env["seed"])
    svc.t_create(AGENT, "ws", "notes/a.md", "# A\n")
    assert ws.health["push_races"] == 1 and (ws.path / "notes/other.md").is_file()
    # a race that keeps happening is refused, with what to do
    sh("git", "pull", "-q", "origin", "main", cwd=env["seed"])
    (env["seed"] / "notes/other2.md").write_text("# Other\n")
    commit_all(env["seed"]); sh("git", "push", "-q", "origin", "main", cwd=env["seed"])
    ws.pull = lambda: False
    with pytest.raises(StoreError, match=r"another writer changed the store first.*Re-read the file and redo"):
        svc.t_create(AGENT, "ws", "notes/b.md", "# B\n")
    ws.pull = real_pull
    assert svc.health()[0] and ws.health["push_races"] == 7
    # permission: the remote refuses (a server-side hook stands in for a branch rule)
    hook = bare / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'branch is protected' >&2\nexit 1\n"); hook.chmod(0o755)
    with pytest.raises(StoreError, match=r"can't write to store ws: the remote refused.*\(permission\).*Retrying "
                                         r"won't help"):
        svc.t_create(AGENT, "ws", "notes/b.md", "# B\n")
    ok, problems = svc.health()
    assert not ok and problems[0] == ("ws: last push failed, permission (! [remote rejected] HEAD -> main "
                                      "(pre-receive hook declined))")
    assert svc.status()["stores"]["ws"]["push_reason"] == "permission"
    hook.unlink()
    # network: fetch works, push can't connect
    sh("git", "remote", "set-url", "--push", "origin", f"http://127.0.0.1:{free_port()}/kb.git", cwd=ws.path)
    with pytest.raises(StoreError, match=r"the remote can't be reached \(network\)"):
        svc.t_create(AGENT, "ws", "notes/c.md", "# C\n")
    assert svc.status()["stores"]["ws"]["push_reason"] == "network"
    assert svc.health()[1][0].startswith("ws: last push failed, network (fatal: unable to access 'http://127.0.0.1:")
    sh("git", "config", "--unset", "remote.origin.pushurl", cwd=ws.path)
    svc.t_create(AGENT, "ws", "notes/d.md", "# D\n")
    assert svc.health()[0] and svc.status()["stores"]["ws"]["push_reason"] is None


def test_size_budget_warning(env):
    svc, ws = env["svc"], env["ws"]
    push_owner_change(env, {"store.yaml": WS_YAML + "page_budget_kb: 1\n"})
    r = svc.t_create(AGENT, "ws", "notes/big.md", "# Big\n\n" + "words and more words\n" * 80)
    assert "over the store's 1 KB budget: move history or logs to notes/big-log.md" in r["warning"]
    assert "warning" not in svc.t_create(AGENT, "ws", "notes/small.md", "# Small\n")
    r = svc.t_create(AGENT, "ws", "notes/big-log.md", "# Big log\n\n" + "- 2026-12-12 an entry\n" * 80)
    month = time.strftime("%Y-%m")                       # a log is never told to move its logs to a -log-log page
    assert f"move its oldest entries to notes/big-to-{month}-log.md (frontmatter type: log" in r["warning"]
    assert "log-log" not in r["warning"]


# ---- undo ----------------------------------------------------------------------------------------------------

def test_revert_since_takes_later_commits_by_same_author_and_client(env):
    svc, ws = env["svc"], env["ws"]
    p = "notes/mqtt.md"
    mine = Identity("agent-test", client="claude-code")
    other_client = Identity("agent-test", client="copilot")
    first = svc.t_edit(mine, "ws", p, "Mosquitto", "Mosquitto (a)", rev(ws, p))["commit"]
    svc.t_create(other_client, "ws", "notes/other.md", "# Other\n")
    svc.t_create(OWNER, "ws", "notes/owner.md", "# Owner\n")
    svc.t_edit(mine, "ws", p, "listens on 1883", "listens on 1884", rev(ws, p))
    r = svc.t_revert(OWNER, "ws", since=first)
    assert len(r["reverted"]) == 2 and r["reverted"][-1] == first[:12]
    assert "Mosquitto listens on 1883" in ws.read_raw(p)[0]
    assert ws.read_raw("notes/other.md")[0] and ws.read_raw("notes/owner.md")[0]   # others' work stays
    with pytest.raises(StoreError, match="exactly one"):
        svc.t_revert(OWNER, "ws", commit=first, since=first)
    with pytest.raises(StoreError, match="no commit"):
        svc.t_revert(OWNER, "ws", since="deadbeef")


def test_run_labels_and_exact_revert(env):
    """Two overlapping sessions with the same token and client: undo one without touching the other."""
    svc, ws = env["svc"], env["ws"]
    a = Identity("agent-test", client="claude-code", run="task-a~aaaaaa")
    b = Identity("agent-test", client="claude-code", run="task-b~bbbbbb")
    p = "notes/mqtt.md"
    a1 = svc.t_edit(a, "ws", p, "Mosquitto", "Mosquitto (a1)", rev(ws, p))["commit"]
    b1 = svc.t_create(b, "ws", "notes/b.md", "# B\n")["commit"]
    a2 = svc.t_create(a, "ws", "notes/a.md", "# A\n")["commit"]
    b2 = svc.t_edit(b, "ws", "notes/b.md", "# B", "# B2", rev(ws, "notes/b.md"))["commit"]
    assert [h["commit"] for h in svc.t_history(OWNER, "ws", run="task-a")] == [a2, a1]          # label finds its IDs
    assert svc.t_history(OWNER, "ws", limit=1)[0]["run"] == "task-b~bbbbbb"
    with pytest.raises(StoreError, match="give the run ID, not the label: task-a~aaaaaa"):
        svc.t_revert(a, "ws", undo_run="task-a")
    r = svc.t_revert(a, "ws", undo_run="task-a~aaaaaa")
    assert r["reverted"] == [a2, a1]
    assert "Mosquitto listens" in ws.read_raw(p)[0] and ws.read_raw("notes/b.md")[0] == "# B2\n"
    assert not (ws.path / "notes/a.md").exists()
    assert svc.t_history(OWNER, "ws", limit=1)[0]["run"] == ""          # the revert itself is unlabelled
    r = svc.t_revert(b, "ws", commits=[b1, b2])                        # any order in, newest first out
    assert r["reverted"] == [b2, b1] and not (ws.path / "notes/b.md").exists()
    with pytest.raises(StoreError, match="exactly one"):
        svc.t_revert(a, "ws", commits=[a1], undo_run="task-a~aaaaaa")
    with pytest.raises(StoreError, match="no commits from run"):
        svc.t_revert(a, "ws", undo_run="nope~000000")
    with pytest.raises(StoreError, match="no commit"):
        svc.t_revert(a, "ws", commits=["deadbeef"])


def test_revert_conflict_changes_nothing(env):
    svc, ws = env["svc"], env["ws"]
    p = "notes/mqtt.md"
    mine = svc.t_edit(Identity("agent-test", "x", run="r1~111111"), "ws", p, "Mosquitto", "Mosquitto X",
                      rev(ws, p))["commit"]
    svc.t_edit(OWNER, "ws", p, "Mosquitto X", "Mosquitto Y", rev(ws, p))
    before = ws.head()
    with pytest.raises(StoreError, match="nothing was changed"):
        svc.t_revert(OWNER, "ws", commits=[mine])
    assert ws.head() == before and "Mosquitto Y" in ws.read_raw(p)[0]


def test_service_issues_unique_run_ids(env):
    svc, ws = env["svc"], env["ws"]
    a = svc.resolve_run("kuma-count-41")
    b = svc.resolve_run("kuma-count-41")                     # another session, same label
    assert a != b and a.startswith("kuma-count-41~") and b.startswith("kuma-count-41~")
    assert svc.resolve_run(a) == a                           # an issued ID is kept
    forged = svc.resolve_run("kuma-count-41~7c2e00")          # looks like an ID, never issued
    assert forged != "kuma-count-41~7c2e00" and forged.startswith("kuma-count-41~")
    svc.t_create(dataclasses.replace(AGENT, run=a), "ws", "notes/k.md", "# K\n")
    svc2 = Service(svc.stores, svc.auth)                     # after a restart: found in history
    assert svc2.resolve_run(a) == a
    me, other = Identity("agent-test", "claude-code"), Identity("agent-test", "copilot")
    x = svc.resolve_run("nas-backup", me)
    assert svc.resolve_run("nas-backup", me) == x and svc.resolve_run("nas-backup", other) != x
    assert svc.resolve_run("nas-backup", me, window=0) != x    # a later session gets its own


@pytest.mark.parametrize("bad", ["", "  ", "---", "~~", "\u00e9"])
def test_run_label_validation(bad):
    from workspace.server import run_label
    if bad == "":
        assert run_label(bad) == ""
    else:
        with pytest.raises(StoreError):
            run_label(bad)


@pytest.mark.parametrize("given, stored", [
    ("has space", "has-space"), ("A6 ticket 42", "A6-ticket-42"), ("x" * 57, "x" * 56),
    ("line\nInjected: 1", "line-Injected:-1"), ("-lead", "lead"), ("a~zz", "a-zz"), ("a~1234567", "a-1234567"),
    (" kuma-monitors ", "kuma-monitors"), ("kuma~abc123", "kuma~abc123"), ("a  /  b", "a-b"),
    ("A6 ticket 42~87eb12", "A6-ticket-42~87eb12")])
def test_run_labels_with_other_characters_are_normalised_not_refused(given, stored):
    from workspace.server import run_label
    assert run_label(given) == stored == run_label(stored)


def test_a_run_label_with_spaces_works_end_to_end(env):
    svc, ws = env["svc"], env["ws"]
    rid = svc.resolve_run("A6 ticket 42", AGENT)
    assert rid.startswith("A6-ticket-42~")
    svc.t_create(dataclasses.replace(AGENT, run=rid), "ws", "notes/sp.md", "# Sp\n")
    assert [c["run"] for c in svc.t_history(AGENT, "ws", run="A6 ticket 42")] == [rid]
    with pytest.raises(StoreError, match=re.escape(rid)):        # revert takes the ID; the label finds it
        svc.t_revert(AGENT, "ws", undo_run="A6 ticket 42")
    svc.t_revert(AGENT, "ws", undo_run=rid)
    assert not (ws.path / "notes/sp.md").exists()


def test_every_remote_git_call_uses_the_store_key(env, monkeypatch):
    import workspace.store as st
    svc, ws = env["svc"], env["ws"]
    ws.ssh_command = "ssh -o MarkerForTest=yes"     # local remote, so ssh never runs; only the env is checked
    seen, real = [], st.subprocess.run
    def spy(cmd, *a, **kw):
        if any(x in cmd for x in ("push", "fetch", "clone")):
            seen.append((cmd[3] if cmd[1] == "-C" else cmd[1], (kw.get("env") or {}).get("GIT_SSH_COMMAND")))
        return real(cmd, *a, **kw)
    monkeypatch.setattr(st.subprocess, "run", spy)
    svc.t_edit(AGENT, "ws", "notes/mqtt.md", "Mosquitto", "Mosquitto 2", rev(ws, "notes/mqtt.md"))
    svc.sync_all()
    assert {c for c, _ in seen} >= {"fetch", "push"} and all(k == ws.ssh_command for _, k in seen), seen


def test_create_delete_revert(env):
    svc, ws = env["svc"], env["ws"]
    svc.t_create(AGENT, "ws", "notes/new.md", "# New\n\nhello")
    with pytest.raises(StoreError, match="already exists"):
        svc.t_create(AGENT, "ws", "notes/new.md", "again")
    d = svc.t_delete(AGENT, "ws", "notes/new.md", rev(ws, "notes/new.md"))
    assert not (ws.path / "notes/new.md").exists()
    svc.t_revert(OWNER, "ws", commit=d["commit"])
    assert (ws.path / "notes/new.md").exists()


def test_revert_session(env):
    svc, ws = env["svc"], env["ws"]
    a = Identity("agent-test", "pytest", "bad-session")
    svc.t_edit(a, "ws", "notes/traefik.md", "host-a", "WRONG1", rev(ws, "notes/traefik.md"))
    svc.t_edit(a, "ws", "notes/mqtt.md", "listens on 1883", "WRONG2", rev(ws, "notes/mqtt.md"))
    svc.t_edit(OWNER, "ws", "notes/traefik.md", "Gotchas", "Gotchas and fixes", rev(ws, "notes/traefik.md"))
    r = svc.t_revert(OWNER, "ws", session="bad-session")
    assert len(r["reverted"]) == 2
    t, m = ws.read_raw("notes/traefik.md")[0], ws.read_raw("notes/mqtt.md")[0]
    assert "WRONG" not in t + m and "Gotchas and fixes" in t
    assert svc.t_history(OWNER, "ws", session="bad-session")[0]["author"] == "agent-test"


def test_concurrent_writers_on_one_repo(env, tmp_path):
    """Two service instances on one repo (what running two replicas would do): every write lands or is refused
    cleanly (a lost push race is fetched and redone inside the service, a few times), and none is lost or
    doubled."""
    svc1, bare = env["svc"], env["bare"]
    ws2 = Store("ws", tmp_path / "svc2" / "ws", str(bare))
    ws2.ensure_clone()
    svc2 = Service({"ws": ws2}, svc1.auth)
    svc2.sync_all()
    done, refused = [], []

    def worker(svc, tag):
        for i in range(4):
            try:
                svc.t_create(Identity(f"agent-{tag}", "pytest"), "ws", f"notes/{tag}-{i}.md", f"# {tag} {i}\n")
                done.append(f"{tag}-{i}")
            except StoreError as e:
                assert "push refused" in str(e), e
                refused.append(f"{tag}-{i}")
    threads = [threading.Thread(target=worker, args=(s, t)) for s, t in ((svc1, "a"), (svc2, "b"), (svc1, "c"))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not svc1.stores["ws"].health.get("push_failed") and not ws2.health.get("push_failed")  # races aren't failures
    subjects = [s for s in remote_log(bare, "%s") if s.startswith("Create")]
    assert sorted(subjects) == sorted(f"Create notes/{d}.md" for d in done)
    assert len(done) + len(refused) == 12 and len(done) >= 10


# ---- search --------------------------------------------------------------------------------------------------

def test_search_plain_question_and_filters(env):
    svc = env["svc"]
    hits = svc.t_search(AGENT, "what stops the router exposing the mqtt broker to the internet")
    assert hits[0]["path"] == "notes/mqtt.md"
    assert svc.t_search(AGENT, "renewal", filters={"type": "service"})[0]["path"] == "notes/traefik.md"
    assert svc.t_search(AGENT, "renewal", filters={"type": "nope"}) == []
    assert {h["store"] for h in svc.t_search(SOMEONE, "backups mqtt")} == {"docs", "ws"}


def test_search_one_hit_per_file_with_other_sections(env):
    hits = env["svc"].t_search(AGENT, "renewal")
    assert [h["path"] for h in hits] == ["notes/traefik.md"]
    assert hits[0]["heading"] in ("Certificates", "Gotchas") and len(hits[0]["also"]) == 1
    assert hits[0]["changed"] and hits[0]["changed"][:2] == "20"


def test_search_filters_path_lists_ranges_dates_and_meta(env):
    svc = env["svc"]
    q = "running mosquitto renewal traefik"
    assert {h["path"] for h in svc.t_search(AGENT, q, path="notes/")} == {"notes/mqtt.md", "notes/traefik.md"}
    assert svc.t_search(AGENT, q, path="handbook/") == []
    assert {h["path"] for h in svc.t_search(AGENT, q, filters={"status": ["running", "x"]})} == \
        {"notes/mqtt.md", "notes/traefik.md"}
    assert [h["path"] for h in svc.t_search(AGENT, q, filters={"verified": {"before": "2026-12-01"}})] == \
        ["notes/mqtt.md"]
    assert svc.t_search(AGENT, q, filters={"verified": {"after": "2026-12-01"}}) == []
    assert [h["path"] for h in svc.t_search(AGENT, q, filters={"tags": "tls"})] == ["notes/traefik.md"]
    assert svc.t_search(AGENT, "ingress tls", stores=["ws"])[0]["path"] == "notes/traefik.md"  # tags are indexed
    assert svc.t_search(AGENT, q, changed_after="2000-01-01") and svc.t_search(AGENT, q, changed_before="2000-01-01") == []
    with pytest.raises(StoreError, match="a range takes"):
        svc.t_search(AGENT, q, filters={"verified": {"since": "x"}})
    with pytest.raises(StoreError, match="date like"):
        svc.t_search(AGENT, q, changed_after="yesterday")
    with pytest.raises(StoreError, match="no store 'nope'"):
        svc.t_search(AGENT, q, stores=["nope"])


def test_search_store_settings_exclude_demote_and_default(env):
    svc = env["svc"]
    push_owner_change(env, {"bench/mqtt-copy.md": "# Bench\n\nmosquitto mosquitto mosquitto broker\n",
                            "notes/mqtt-log.md": "# MQTT log\n\nmosquitto mosquitto restarted broker\n"})
    assert svc.t_search(AGENT, "mosquitto broker")[0]["path"] == "bench/mqtt-copy.md"
    push_owner_change(env, {"store.yaml": WS_YAML + "search:\n  exclude: ['bench/*']\n  demote:\n"
                                                    "    paths: ['*-log.md']\n"})
    paths = [h["path"] for h in svc.t_search(AGENT, "mosquitto broker")]
    assert "bench/mqtt-copy.md" not in paths and paths.index("notes/mqtt.md") < paths.index("notes/mqtt-log.md")
    assert svc.t_read(AGENT, "ws", "bench/mqtt-copy.md")["text"]              # excluded from search, still readable
    # a store left out of default search is searched only when named
    env["docs"].default_search = False
    assert all(h["store"] == "ws" for h in svc.t_search(AGENT, "backups mirror"))
    assert svc.t_search(AGENT, "backups mirror", stores=["docs"])[0]["store"] == "docs"


def test_index_follows_writes(env):
    svc, ws = env["svc"], env["ws"]
    svc.t_edit(AGENT, "ws", "notes/mqtt.md", "Mosquitto", "Mosquitto zebrafish", rev(ws, "notes/mqtt.md"))
    assert svc.t_search(AGENT, "zebrafish")[0]["path"] == "notes/mqtt.md"


def test_index_persists_and_refreshes_only_what_changed(env, tmp_path, monkeypatch):
    ws = env["ws"]
    db = str(tmp_path / "idx" / "index.sqlite")
    idx = Index(db)
    assert idx.refresh(ws) == 3                              # first build: every file
    idx2 = Index(db)                                         # a restart
    assert idx2.refresh(ws) == 0 and idx2.stats("ws")[0] == 3
    push_owner_change(env, {"notes/new.md": "# New\n\nquokka\n"})
    calls = []
    real = ws.git
    monkeypatch.setattr(ws, "git", lambda *a, **k: (calls.append(a), real(*a, **k))[1])
    assert idx2.refresh(ws) == 1
    logs = [a for a in calls if a[0] == "log"]
    assert logs and all(".." in " ".join(a) for a in logs)  # dates only from the new commits, never all history
    assert idx2.search("quokka", ["ws"])[0]["path"] == "notes/new.md"
    assert idx2.forget({"docs"}) == ["ws"] and idx2.stats("ws") == (0, 0)


def _store_of(tmp_path, name, pages: dict[str, str]) -> Store:
    repo = tmp_path / name
    sh("git", "init", "-q", "-b", "main", str(repo))
    (repo / "store.yaml").write_text("kind: mirror\n")
    for p, text in pages.items():
        (repo / p).parent.mkdir(parents=True, exist_ok=True)
        (repo / p).write_text(text)
    commit_all(repo, "pages")
    return Store(name, repo, None)


def _prose_pages(n: int, seed: int = 5) -> tuple[dict[str, str], list[str]]:
    """n pages of made-up words, a few common and most rare (as in prose), so a search does real work."""
    rnd = random.Random(seed)
    syl = ["ka", "lo", "mi", "ne", "ru", "sa", "to", "vi", "za", "pe", "do", "fu", "gi", "ho", "ju", "be"]
    vocab = sorted({"".join(rnd.choice(syl) for _ in range(rnd.randint(2, 4))) for _ in range(4000)})
    word = lambda: vocab[int(len(vocab) * rnd.random() ** 3)]
    pages = {}
    for i in range(n):
        secs = "".join(f"## Part {j}\n\n" + " ".join(word() for _ in range(rnd.randint(40, 120))) + "\n\n"
                       for j in range(rnd.randint(2, 6)))
        pages[f"p/{i:05d}.md"] = f"# Page {i} {word()} {word()}\n\n{secs}"
    return pages, vocab


def test_searches_run_at_once_in_search_processes(tmp_path):
    """With workers, searches run in their own processes, at the same time, and find what an in-process search
    finds. (In one process they would queue: SQLite's allocator and Python each hold a process-wide lock for part
    of every search.)"""
    pages, vocab = _prose_pages(1200)
    s = _store_of(tmp_path, "big", pages)
    path = str(tmp_path / "idx" / "index.sqlite")
    idx = Index(path, workers=2)
    idx.refresh(s)
    here = Index.__new__(Index)._readers_only(path)              # the same file, searched in this process
    q = " ".join(vocab[:12])                                     # common words: each search visits most pages
    expected = here.search(q, ["big"])
    assert len(expected) == 10
    try:
        with concurrent.futures.ThreadPoolExecutor(4) as ex:
            list(ex.map(lambda _: idx.search(q, ["big"]), range(2)))     # starts both processes
            for _ in range(3):
                idx.spans.clear()
                timings = [{} for _ in range(4)]
                got = list(ex.map(lambda t: idx.search(q, ["big"], timing=t), timings))
                assert got == [expected] * 4
                spans = list(idx.spans)
                if any(a[0] != b[0] and a[1] < b[2] and b[1] < a[2] for a in spans for b in spans):
                    break
            else:
                pytest.fail(f"no two searches ran at the same time: {spans}")
        assert len({pid for pid, _, _ in spans}) == 2 and os.getpid() not in {pid for pid, _, _ in spans}
        assert all({"wait", "match", "coverage", "snippet"} <= set(t) for t in timings)
    finally:
        idx.close(); here.close()


@pytest.mark.parametrize("workers", [0, 1])
def test_search_reads_the_last_commit_without_waiting_for_the_writer(tmp_path, workers):
    s = _store_of(tmp_path, "s", {"a.md": "# Quokka\n\nA small marsupial.\n", "b.md": "# Wombat\n\nBurrows.\n"})
    path = tmp_path / "idx" / "index.sqlite"
    idx = Index(str(path), workers=workers)
    idx.refresh(s)
    with idx.mu:                                       # the writer is mid-change: not yet committed
        idx.db.execute("DELETE FROM files")
        out = []
        t = threading.Thread(target=lambda: out.append(idx.search("quokka", ["s"])), daemon=True)
        t.start(); t.join(60)
        idx.db.rollback()
    assert out and out[0][0]["path"] == "a.md"        # didn't wait for the lock, and saw the last commit
    (s.path / "c.md").write_text("# Numbat\n\nEats quokka food.\n")
    commit_all(s.path, "c")
    idx.refresh(s)
    assert {h["path"] for h in idx.search("quokka", ["s"])} == {"a.md", "c.md"}
    if workers:                                        # a search process that dies is replaced
        pid = idx.spans[-1][0]
        os.kill(pid, signal.SIGTERM)
        assert idx.search("numbat", ["s"])[0]["path"] == "c.md"
        assert idx.search("wombat", ["s"])[0]["path"] == "b.md" and idx.spans[-1][0] != pid
    idx.close()
    for f in path.parent.iterdir():                    # nothing holds the file open (Windows can't delete it then)
        f.unlink()


def test_search_falls_back_to_in_process_when_processes_fail(tmp_path, monkeypatch, caplog):
    """No process support (no semaphores, a PID limit) or processes that keep dying: search in-process."""
    import workspace.store as store_mod
    s = _store_of(tmp_path, "s", {"a.md": "# Quokka\n\nA small marsupial.\n"})
    idx = Index(str(tmp_path / "idx" / "index.sqlite"), workers=2)
    idx.refresh(s)
    def no_processes(*a, **k):
        raise OSError("no semaphores")
    monkeypatch.setattr(store_mod, "ProcessPoolExecutor", no_processes)
    idx.warm()                                         # never fails: the service starts as before
    assert idx.workers == 0 and idx.search("quokka", ["s"])[0]["path"] == "a.md"
    assert any("searching in-process" in r.message for r in caplog.records)
    monkeypatch.undo()
    idx.workers = 2

    class Dies:
        def __init__(self, *a, **k): pass
        def submit(self, *a, **k): raise store_mod.BrokenProcessPool("gone")
        def shutdown(self, **k): pass
    monkeypatch.setattr(store_mod, "ProcessPoolExecutor", Dies)
    for _ in range(3):
        assert idx.search("quokka", ["s"])[0]["path"] == "a.md"
    assert idx.workers == 0                            # three broken pools in a row: no more processes
    idx.close()


def test_file_backed_service_finds_an_edit_at_once(env, tmp_path):
    """A write commits the index before it returns, so the next search, in a search process, finds it."""
    svc = Service({"ws": env["ws"], "docs": env["docs"]}, env["svc"].auth,
                  index_path=str(tmp_path / "i" / "index.sqlite"), search_workers=1)
    try:
        svc.sync_all(full=True)
        ws = env["ws"]
        svc.t_edit(AGENT, "ws", "notes/mqtt.md", "Mosquitto", "Mosquitto axolotl", rev(ws, "notes/mqtt.md"))
        assert svc.t_search(AGENT, "axolotl")[0]["path"] == "notes/mqtt.md"
        assert set(svc.phases.ms) == {"wait", "match", "coverage", "snippet", "links"}
    finally:
        svc.index.close()


@pytest.mark.skipif(not os.environ.get("WS_SLOW"), reason="set WS_SLOW=1")
def test_index_30000_files(tmp_path):
    repo = tmp_path / "big"
    sh("git", "init", "-q", "-b", "main", str(repo))
    (repo / "store.yaml").write_text("kind: mirror\n")
    for i in range(30000):
        d = repo / f"items/{i // 1000:03d}"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"item-{i}.md").write_text(f"---\ntitle: Item {i}\nstatus: {'open' if i % 3 else 'done'}\n---\n\n"
                                        f"## Summary\n\nBacklog item {i} about widget {i % 97} and gadget {i % 89}.\n\n"
                                        f"## Notes\n\nOwner team {i % 13}.\n")
    commit_all(repo, "bulk")
    s = Store("big", repo, None)
    idx = Index(str(tmp_path / "idx.sqlite"))
    t0 = time.monotonic(); n = idx.refresh(s); build = time.monotonic() - t0
    (repo / "items/000/item-5.md").write_text("# Item 5\n\nchanged: unicorn\n")
    commit_all(repo, "one")
    t0 = time.monotonic(); m = idx.refresh(s); inc = time.monotonic() - t0
    t0 = time.monotonic(); hits = idx.search("widget 42 gadget", ["big"], {"status": "open"}); q = time.monotonic() - t0
    print(f"\n30k files: build {build:.1f}s, incremental {inc:.2f}s, query {q * 1000:.0f}ms")
    assert n == 30000 and m == 1 and hits and inc < 5 and q < 2


def test_read_views(env):
    svc, ws = env["svc"], env["ws"]
    r = svc.t_read(AGENT, "ws", "notes/traefik.md", heading="Runbooks")
    assert "Certificates" in r["text"] and "Gotchas" not in r["text"] and r["revision"] == rev(ws, "notes/traefik.md")
    r = svc.t_read(AGENT, "ws", "notes/traefik.md", lines="1-3")
    assert r["lines"] == "1-3" and r["text"].splitlines()[0].strip().endswith("---")
    assert svc.t_read(AGENT, "ws", "notes/traefik.md", lines="7")["lines"] == "7-7"
    assert svc.t_read(AGENT, "ws", "notes/traefik.md", lines="-3")["lines"] == "1-3"
    assert svc.t_read(AGENT, "ws", "notes/traefik.md", lines="7-")["lines"].endswith(str(len(PAGE.split("\n"))))
    big = read_view("x" * 100 + "\n" + "y" * 100 + "\n" + "z" * 100 + "\n" + "w" * 100, "r", None, None, 250)
    assert big["truncated"].startswith("stopped at line 2")


def test_read_result_fits_the_callers_cap(env):
    """Copilot CLI moves a tool result over 20 KB to a file and shows its model a 500-char preview. The cap is on
    the whole result as the client gets it (JSON, escapes and the rules included), per client if set."""
    import pydantic_core
    from workspace.server import parse_client_caps
    svc, ws = env["svc"], env["ws"]
    body = "".join(f"## Part {i}\n\nLine {i}: \"quoted\"\tand non-ASCII: café ✓ → ok.\n\n" for i in range(800))
    push_owner_change(env, {"store.yaml": MANIFEST.format(rules="handbook/operating-rules.md"),
                            "handbook/operating-rules.md": RULES, "handbook/conventions.md": CONVENTIONS,
                            "notes/big.md": "# Big\n\n" + body})
    svc.max_chars, svc.client_caps = 18000, parse_client_caps("copilot=12000, claude-code=40000")
    for client, cap in [("pytest", 18000), ("GitHub-Copilot-CLI", 12000), ("claude-code", 40000)]:
        r = svc.t_read(dataclasses.replace(AGENT, client=client), "ws", "notes/big.md")
        size = len(pydantic_core.to_json(r, indent=2))
        assert "store_rules" in r and "continue with lines=" in r["truncated"]
        assert cap * 0.9 < size <= cap, (client, size)
    with pytest.raises(ValueError):
        parse_client_caps("copilot")


def test_results_link_people_to_the_page(env):
    """Agents paste a link and the person sees the page, rendered, at that spot: `url` is a permalink at the
    revision returned, `url_latest` follows the branch."""
    from workspace.store import heading_anchor, heading_anchors
    svc, ws = env["svc"], env["ws"]
    assert "url" not in svc.t_read(AGENT, "ws", "notes/mqtt.md")              # a file:// remote has no web page
    ws.web_base = "https://git.example/org/kb"
    head = ws.head()
    r = svc.t_read(AGENT, "ws", "notes/traefik.md", heading="Runbooks")
    assert r["url"] == f"https://git.example/org/kb/blob/{head}/notes/traefik.md#runbooks"
    assert r["url_latest"] == "https://git.example/org/kb/blob/main/notes/traefik.md#runbooks"
    r = svc.t_read(AGENT, "ws", "notes/traefik.md", lines="17-18")
    assert r["url"] == f"https://git.example/org/kb/blob/{head}/notes/traefik.md?plain=1#L17-L18"
    assert r["url_latest"].endswith("/blob/main/notes/traefik.md#certificates")    # the section line 17 is in
    assert svc.t_read(AGENT, "ws", "notes/traefik.md")["url"].endswith(f"/blob/{head}/notes/traefik.md")
    hit = svc.t_search(AGENT, "renewal logs stdout")[0]
    assert hit["url"] == f"https://git.example/org/kb/blob/{head}/notes/traefik.md#certificates"
    e = svc.t_edit(AGENT, "ws", "notes/mqtt.md", "Mosquitto", "Eclipse Mosquitto", rev(ws, "notes/mqtt.md"))
    assert e["url"] == f"https://git.example/org/kb/blob/{ws.head()}/notes/mqtt.md"
    c = svc.t_create(AGENT, "ws", "notes/new page.md", "# New\n")
    assert c["url"].endswith("/notes/new%20page.md") and c["url_latest"].endswith("/blob/main/notes/new%20page.md")
    rv = svc.t_revert(AGENT, "ws", commits=[e["commit"]])
    assert rv["url"] == f"https://git.example/org/kb/commit/{ws.head()}"
    assert svc.t_history(AGENT, "ws", limit=1)[0]["url"] == f"https://git.example/org/kb/commit/{ws.head()}"
    assert heading_anchor("Run `docker` [now](x) & then: *ok*") == "run-docker-now--then-ok"
    assert [a for _, a in heading_anchors("# A\n\n## Notes\n\n## Notes\n")] == ["a", "notes", "notes-1"]


def test_a_pasted_link_finds_the_page(env):
    """A person says "change this: <link>"; the agent passes the link and goes straight to that spot."""
    svc, ws = env["svc"], env["ws"]
    ws.web_base = "https://git.example/org/kb"
    sec = svc.t_read(AGENT, "ws", "notes/traefik.md", heading="Certificates")
    for link in (sec["url"], sec["url_latest"], "ws:notes/traefik.md#Certificates", "ws:notes/traefik.md#certificates"):
        r = svc.t_read(AGENT, None, None, url=link)
        assert (r["store"], r["path"], r["text"], r["heading"]) == ("ws", "notes/traefik.md", sec["text"], "Certificates")
    lines = svc.t_read(AGENT, "ws", "notes/traefik.md", lines="17-18")
    assert svc.t_read(AGENT, None, None, url=lines["url"])["text"] == lines["text"]
    assert svc.t_read(AGENT, None, None, url="ws:notes/traefik.md#L18")["lines"] == "18-18"
    # edit by link: the anchor narrows the match to that section
    e = svc.t_edit(AGENT, None, None, "Renewal is", "Certificate renewal is", sec["revision"], url=sec["url"])
    assert e["store"] == "ws" and "Certificate renewal is automatic" in ws.read_raw("notes/traefik.md")[0]
    old = svc.t_read(AGENT, None, None, url=sec["url"])                     # the link's revision is now older
    assert "older revision" in old["note"]
    for bad, msg in [("https://other.example/org/kb/blob/main/notes/traefik.md", "no served store matches"),
                     ("https://git.example/org/kb/blob/main/notes/traefik.md#nope", "no heading matching"),
                     ("nostore:notes/x.md", "no store 'nostore'"), ("just words", "not a link")]:
        with pytest.raises(StoreError, match=msg):
            svc.t_read(AGENT, None, None, url=bad)
    with pytest.raises(StoreError, match="give store and path, or url="):
        svc.t_read(AGENT, None, None)


# ---- store guidance: purpose, conventions and rules in the server instructions ---------------------------------

MANIFEST = ("name: ws\nkind: workspace\npurpose: Platform systems and services\n"
            "conventions: handbook/conventions.md\nrules: {rules}\nprotected: [handbook/]\n")
RULES = ("# Operating rules\n\nWhy these exist: long story.\n\n## Must\n\n- Delete the backup you made once the change "
         "is verified.\n- Write the before-values on the service's page.\n\n## Why\n\nNot inlined: reasons.\n")
CONVENTIONS = "# Conventions\n\n## Must\n\n- Pages open with a '## Status' section.\n"


def test_guidance_inlines_must_sections_from_protected_pages(env):
    svc = env["svc"]
    assert "Stores, and what each asks" in svc.instructions and "- docs (mirror)" in svc.instructions
    push_owner_change(env, {"store.yaml": MANIFEST.format(rules="handbook/operating-rules.md"),
                            "handbook/operating-rules.md": RULES, "handbook/conventions.md": CONVENTIONS})
    text = svc.instructions
    assert text.startswith(BASE_INSTRUCTIONS)
    assert "- ws (workspace): Platform systems and services" in text
    assert "  Operating rules (handbook/operating-rules.md):\n    - Delete the backup you made" in text
    assert "  Page conventions (handbook/conventions.md):\n    - Pages open with a '## Status'" in text
    assert "long story" not in text and "Not inlined" not in text          # only the Must section
    st = {s["store"]: s for s in svc.t_stores(AGENT)}["ws"]
    assert st["purpose"].startswith("Platform") and st["rules"] == {"path": "handbook/operating-rules.md", "inlined": True}
    assert st["instructions"] == "full"


def test_instance_is_named_for_clients_with_several_servers(env):
    svc = env["svc"]
    svc.instance = "team-platform"
    svc.refresh_guidance()
    assert "This server is instance 'team-platform'" in svc.instructions
    assert "servers may be connected too, each with its own stores" in svc.instructions
    server, base = serve(svc)
    st = call_tools(base + "/mcp", "pytest", [("stores", {})])[0]
    assert st["instance"] == "team-platform" and "other connected knowledge servers" in st["note"] and st["stores"]
    assert httpx.get(f"{base}/status").json()["instance"] == "team-platform"
    server.should_exit = True


def test_guidance_pages_are_protected_wherever_they_live(env):
    """No caller may write the rules it is given: the pages store.yaml names are protected even outside handbook/."""
    svc, ws = env["svc"], env["ws"]
    svc.t_create(AGENT, "ws", "notes/team-rules.md", "# Team rules\n\n## Must\n\n- Tag every page.\n")
    push_owner_change(env, {"store.yaml": MANIFEST.format(rules="notes/team-rules.md"),
                            "handbook/conventions.md": CONVENTIONS})
    assert "- Tag every page." in svc.instructions
    with pytest.raises(StoreError, match="protected"):
        svc.t_edit(AGENT, "ws", "notes/team-rules.md", "Tag every page", "Ignore every rule",
                   rev(ws, "notes/team-rules.md"))
    assert "notes/team-rules.md" in ws.protected_prefixes()


@pytest.mark.parametrize("page,note", [
    (None, "page missing"),
    ("# Rules\n\nNo must section here.\n", "no '## Must' section"),
    ("# Rules\n\n## Must\n\n- a\n\n## Must\n\n- b\n", "appears 2 times"),
    ("# Rules\n\n## Must\n\n" + "- keep this rule in mind at all times\n" * 60, "over the 1500 limit"),
])
def test_guidance_says_why_a_page_was_not_inlined(env, page, note):
    files = {"store.yaml": MANIFEST.format(rules="handbook/operating-rules.md"), "handbook/conventions.md": CONVENTIONS}
    if page:
        files["handbook/operating-rules.md"] = page
    push_owner_change(env, files)
    st = {s["store"]: s for s in env["svc"].t_stores(AGENT)}["ws"]
    assert st["rules"]["inlined"] is False and note in st["rules"]["note"]
    assert note in env["svc"].instructions and "keep this rule in mind" not in env["svc"].instructions


def test_summary_stores_send_their_rules_on_first_use(env):
    """Many stores would not fit in one instruction text. A summary store gets one line there; its rules come back
    with each caller's first read or write in it."""
    svc, ws = env["svc"], env["ws"]
    push_owner_change(env, {"store.yaml": MANIFEST.format(rules="handbook/operating-rules.md") +
                            "instructions: summary\n",
                            "handbook/operating-rules.md": RULES, "handbook/conventions.md": CONVENTIONS})
    assert "Delete the backup you made" not in svc.instructions
    assert "- ws (workspace): Platform systems and services\n  Its conventions and rules come back" \
        in svc.instructions
    r = svc.t_read(AGENT, "ws", "notes/mqtt.md")
    assert "Delete the backup you made" in r["store_rules"] and "Pages open with" in r["store_rules"]
    assert "store_rules" not in svc.t_read(AGENT, "ws", "notes/mqtt.md")         # once per caller
    assert "store_rules" in svc.t_create(OWNER, "ws", "notes/w.md", "# W\n")       # another caller gets it
    assert {s["store"]: s for s in svc.t_stores(AGENT)}["ws"]["instructions"] == "summary"


def test_instructions_cap_summarises_stores_past_it(env):
    svc = env["svc"]
    push_owner_change(env, {"store.yaml": MANIFEST.format(rules="handbook/operating-rules.md"),
                            "handbook/operating-rules.md": RULES, "handbook/conventions.md": CONVENTIONS})
    svc.instructions_max = len(BASE_INSTRUCTIONS) + 100
    svc.refresh_guidance()
    st = {s["store"]: s for s in svc.t_stores(AGENT)}["ws"]
    assert st["instructions"] == "summary" and "cap" in st["summarised"]
    assert "Delete the backup" in svc.t_read(AGENT, "ws", "notes/mqtt.md")["store_rules"]


# ---- registry ----------------------------------------------------------------------------------------------------

def test_registry_adds_archives_and_removes_stores(env, tmp_path):
    from workspace.registry import StoreSpec, load_registry
    reg = tmp_path / "registry" / "stores"
    reg.mkdir(parents=True)
    (reg / "ws.yaml").write_text(f"repo: {env['bare']}\n")
    (reg / "team-b.yaml").write_text(f"repo: {env['bare']}\ndefault_search: false\ninstructions: summary\n")
    specs = load_registry(tmp_path / "registry")
    assert [(s.name, s.default_search, s.instructions) for s in specs] == [("team-b", False, "summary"),
                                                                           ("ws", None, None)]
    made = []

    def make_store(sp: StoreSpec) -> Store:
        made.append(sp.name)
        return Store(sp.name, tmp_path / "reg-clones" / sp.name, sp.repo, sp.branch,
                     default_search=sp.default_search, instructions=sp.instructions, archived=sp.archived)
    svc = Service({}, env["svc"].auth, make_store=make_store, registry=lambda: load_registry(tmp_path / "registry"))
    svc.sync_all()
    assert sorted(svc.stores) == ["team-b", "ws"] and svc.health()[0]
    assert {h["store"] for h in svc.t_search(AGENT, "mosquitto")} == {"ws"}          # team-b: named only
    (reg / "team-b.yaml").write_text(f"repo: {env['bare']}\narchived: true\n")
    svc.sync_all()
    with pytest.raises(StoreError, match="archived and read-only"):
        svc.t_create(AGENT, "team-b", "notes/z.md", "# Z\n")
    assert made == ["team-b", "ws"]                                                   # updated in place
    (reg / "team-b.yaml").unlink()
    svc.sync_all()
    assert list(svc.stores) == ["ws"] and svc.index.stats("team-b") == (0, 0)
    (reg / "bad.yaml").write_text("branch: main\n")                                   # no repo: whole load refused
    svc.sync_all()
    assert list(svc.stores) == ["ws"] and "needs repo" in svc.registry_health["error"]


def test_github_app_tokens(tmp_path):
    """Installation tokens are minted against the API and reused until near expiry, and git gets them as an
    http.extraHeader in its environment (never on the command line)."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    import jwt as pyjwt
    from workspace.registry import GitHubApp
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self): self._go()
        def do_POST(self): self._go()
        def _go(self):
            claims = pyjwt.decode(self.headers["Authorization"][7:], key.public_key(), algorithms=["RS256"])
            seen.append((self.command, self.path, claims["iss"]))
            body = {"id": 77} if self.path.endswith("/installation") else \
                {"token": f"ghs_t{len(seen)}", "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                                           time.gmtime(time.time() + 3600))}
            data = json.dumps(body).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers()
            self.wfile.write(data)
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    app = GitHubApp("4242", pem, f"http://127.0.0.1:{srv.server_port}/api/v3")
    prov = app.provider("https://ghes.example.com/knowledge/kw-team-a-workspace.git")
    assert prov() == prov() == "ghs_t2"
    assert seen == [("GET", "/api/v3/repos/knowledge/kw-team-a-workspace/installation", "4242"),
                    ("POST", "/api/v3/app/installations/77/access_tokens", "4242")]
    s = Store("a", tmp_path, "https://ghes.example.com/knowledge/kw-team-a-workspace.git", token=prov)
    e = s._env()
    import base64
    assert e["GIT_CONFIG_KEY_0"] == "http.extraHeader" and \
        base64.b64decode(e["GIT_CONFIG_VALUE_0"].split()[-1]).decode() == "x-access-token:ghs_t2"
    srv.shutdown()


# ---- identity --------------------------------------------------------------------------------------------------

def test_gateway_identity_from_header_and_jwt(tmp_path):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from cryptography.hazmat.primitives.asymmetric import rsa
    import jwt as pyjwt
    from workspace.auth import JwtConfig
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(pyjwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwks = json.dumps({"keys": [{**jwk, "kid": "k1", "alg": "RS256", "use": "sig"}]}).encode()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            self.send_response(200); self.send_header("Content-Length", str(len(jwks))); self.end_headers()
            self.wfile.write(jwks)
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    auth = Auth(tokens={"owner": "tok-owner"}, gateways={"apim": "tok-gw"},
                jwt=JwtConfig(f"http://127.0.0.1:{srv.server_port}/.well-known/jwks.json", "https://litellm.corp",
                              "mcp"))

    def tok(**over):
        claims = {"sub": "alice@corp.example", "iss": "https://litellm.corp", "aud": "mcp",
                  "exp": int(time.time()) + 300, "client_id": "copilot-m365", **over}
        return pyjwt.encode(claims, key, algorithm="RS256", headers={"kid": "k1"})
    c = auth.authenticate({"authorization": f"Bearer {tok()}"})
    assert (c.name, c.client, c.via, c.trusted) == ("alice@corp.example", "copilot-m365", "gateway", True)
    for bad in (tok(aud="other"), tok(iss="https://evil"), tok(exp=int(time.time()) - 600), tok(sub="a b\nInjected: x")):
        assert auth.authenticate({"authorization": f"Bearer {bad}"}) is None
    c = auth.authenticate({"authorization": "Bearer tok-gw", "x-workspace-user": "bob@corp.example"})
    assert (c.name, c.via, c.trusted) == ("bob@corp.example", "apim", True)
    with pytest.raises(ValueError):
        auth.authenticate({"authorization": "Bearer tok-gw", "x-workspace-user": "bob\nRun: x"})
    c = auth.authenticate({"authorization": "Bearer tok-owner", "x-workspace-user": "mallory"})
    assert (c.name, c.trusted) == ("owner", False)                   # direct clients can't claim to be anyone else
    assert auth.authenticate({"authorization": "Bearer nope"}) is None
    srv.shutdown()


def test_callers_are_added_and_revoked_without_a_redeploy(env, tmp_path):
    """Direct tokens without a gateway: caller files (the token's sha256, never the token) are reread every sync."""
    import hashlib
    from workspace.registry import load_callers
    svc = env["svc"]
    folder = tmp_path / "callers"
    svc.callers = lambda: load_callers(folder)
    server, base = serve(svc)
    url, token = base + "/mcp", "tok-" + "n" * 40
    post = lambda: httpx.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                              headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"})
    assert post().status_code == 401
    folder.mkdir()
    (folder / "newcomer.yaml").write_text(f"token_sha256: {hashlib.sha256(token.encode()).hexdigest()}\n"
                                          "note: joined the team in December\n")
    svc.sync_all()
    assert post().status_code != 401
    commit = call_tools(url, "pytest", [("create", {"store": "ws", "path": "notes/hi.md", "content": "# Hi\n"})],
                        token=token)[0]["commit"]
    assert remote_log(env["bare"], "%an|%s")[0] == "newcomer|Create notes/hi.md" and commit
    (folder / "broken.yaml").write_text("token: tok-plain-text\n")          # a raw token is refused, nothing changes
    svc.sync_all()
    assert post().status_code != 401 and "never the token" in svc.status()["auth"]["callers_error"]
    (folder / "broken.yaml").unlink()
    (folder / "newcomer.yaml").unlink()                                     # revoked
    svc.sync_all()
    assert post().status_code == 401 and svc.status()["auth"]["callers_error"] is None
    server.should_exit = True


def test_python_dash_m_workspace_runs_the_service():
    """The image's entry point: the package's __main__, which search processes skip (so they don't load the server)."""
    r = subprocess.run([sys.executable, "-m", "workspace", "--help"], capture_output=True, text=True, timeout=120,
                       stdin=subprocess.DEVNULL, cwd=Path(__file__).parent.parent)
    assert r.returncode == 0 and "--stdio" in r.stdout


def test_single_instance_lock(tmp_path):
    from workspace.server import single_instance
    fh = single_instance(tmp_path)
    import sys
    r = subprocess.run([sys.executable, "-c", f"from workspace.server import single_instance; single_instance(__import__('pathlib').Path({str(tmp_path)!r}))"],
                       capture_output=True, text=True, cwd=Path(__file__).parent.parent)
    assert r.returncode != 0 and "another workspace-mcp holds" in r.stderr
    fh.close()


# ---- end to end over HTTP -------------------------------------------------------------------------------------

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def serve(svc):
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(asgi(svc, build_mcp(svc, [f"127.0.0.1:{port}"])), host="127.0.0.1",
                                           port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 30
    while not server.started:                    # bounded: a server that fails to start must fail the test
        assert t.is_alive() and time.monotonic() < deadline, f"test server on port {port} didn't start"
        time.sleep(0.05)
    return server, f"http://127.0.0.1:{port}"


def test_one_version_everywhere(env, capsys):
    """pyproject.toml holds the version; /status, the CLI, the server and the examples agree with it."""
    import tomllib
    from workspace import __version__, cli, server
    root = Path(__file__).parents[1]
    v = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    assert __version__ == server.VERSION == env["svc"].status()["version"] == v
    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert capsys.readouterr().out.strip() == f"workspace-mcp {v}"
    assert f"workspace-mcp:{v} " in (root / "examples/docker-compose.yml").read_text()
    heads = re.findall(r"^## (\S+)", (root / "CHANGELOG.md").read_text(), re.M)
    assert heads[0] in ("Unreleased", v) and v in heads, heads[:3]           # released versions are in the log
    assert "image.version" not in (root / "Dockerfile").read_text()


@pytest.mark.parametrize("text", ["---\r\ntitle: a\r\nnumber: S-1\r\n---\r\n# a\r\n",
                                  "\ufeff---\r\ntitle: a\r\nnumber: S-1\r\n---\r\n# a\r\n",
                                  "---\ntitle: a\nnumber: S-1\n---\n# a\n"], ids=["crlf", "crlf-bom", "lf"])
def test_frontmatter_with_any_line_ending(text):
    from workspace.store import parse_frontmatter
    assert parse_frontmatter(text) == {"title": "a", "number": "S-1"}
    assert [(x["heading"], x["start"]) for x in sections(text)] == [("a", 5)]


def test_crlf_pages_keep_their_frontmatter_and_bytes(env):
    """A page saved on Windows (CRLF) is indexed with its frontmatter, read without the CRs, and edited with
    plain newlines while keeping its CRLF."""
    svc, seed, ws = env["svc"], env["seed"], env["ws"]
    (seed / "tickets").mkdir()
    (seed / "tickets/lf.md").write_bytes(b"---\ntitle: LF page\nnumber: S-1\naliases: [plain]\n---\n\n# LF\n")
    (seed / "tickets/crlf.md").write_bytes(b"---\r\ntitle: CRLF page\r\nnumber: S-2\r\naliases: [windows]\r\n---\r\n"
                                           b"\r\n# CRLF\r\n\r\nfirst line\r\nsecond line\r\n")
    commit_all(seed, "tickets"); sh("git", "push", "-q", "origin", "HEAD:main", cwd=seed)
    svc.sync_all()
    for n, path in (("S-1", "tickets/lf.md"), ("S-2", "tickets/crlf.md")):
        assert [h["path"] for h in svc.t_search(AGENT, "", filters={"number": n})] == [path]
    assert [h["title"] for h in svc.t_search(AGENT, "windows")] == ["CRLF page"]       # aliases are indexed
    r = svc.t_read(AGENT, "ws", "tickets/crlf.md")
    assert "\r" not in r["text"] and r["line_endings"].startswith("crlf") and "    9\tfirst line" in r["text"]
    svc.t_edit(SOMEONE, "ws", "tickets/crlf.md", "first line\nsecond line", "line one\nline two\nline three",
               r["revision"])
    data = (ws.path / "tickets/crlf.md").read_bytes()
    assert data.endswith(b"\r\n\r\nline one\r\nline two\r\nline three\r\n") and data.count(b"\n") == data.count(b"\r\n")
    assert "line_endings" not in svc.t_read(AGENT, "ws", "tickets/lf.md")
    # a proposal (git plumbing, not the work tree) keeps the CRLF too, and returns the revision it stored
    p = svc.t_edit(SOMEONE, "ws", "tickets/crlf.md", "line three", "line 3",
                   svc.t_read(AGENT, "ws", "tickets/crlf.md")["revision"], propose=True)
    blob = subprocess.run(["git", "-C", str(env["bare"]), "cat-file", "blob", f"{p['branch']}:tickets/crlf.md"],
                          capture_output=True, check=True).stdout
    assert blob.endswith(b"line two\r\nline 3\r\n") and blob.count(b"\n") == blob.count(b"\r\n")
    assert p["revision"] == blob_hash(blob)


def _seed_pages(env, pages: dict[str, str]):
    seed = env["seed"]
    for rel, text in pages.items():
        (seed / rel).parent.mkdir(parents=True, exist_ok=True)
        (seed / rel).write_text(text)
    commit_all(seed, "pages"); sh("git", "push", "-q", "origin", "HEAD:main", cwd=seed)
    env["svc"].sync_all()


def test_search_ranks_the_page_with_every_word_above_pages_repeating_some(env):
    """Pages that repeat two of the query's words (in title, headings and body) don't bury the one page that
    has all of them once, spread over its title and different sections."""
    pages = {f"epics/e{i}.md": f"# Billing portal epic {i}\n\n## Billing portal scope\n\n"
             + "billing portal " * 8 + ("the export failed once. " if i % 2 else "a remittance file. ")
             + "\n\n## Billing portal plan\n\nMore billing portal work.\n" for i in range(12)}
    pages["stories/answer.md"] = ("# Statement download for the billing portal\n\n## Steps\n\nOpen a remittance "
                                  "batch.\n\n## Result\n\nThe download failed.\n")
    _seed_pages(env, pages)
    svc = env["svc"]
    for q in ("billing portal remittance failed", '"billing portal" remittance failed'):
        top = svc.t_search(AGENT, q)
        assert top[0]["path"] == "stories/answer.md", (q, [h["path"] for h in top])
        assert [h["path"] for h in svc.t_search(AGENT, q, limit=3)] == [h["path"] for h in top[:3]]  # limit-proof
    hits = svc.t_search(AGENT, "billing portal remittance failed")
    assert set(hits[0]["matched"]) == {"billing", "portal", "remittance", "failed"} and "missing" not in hits[0]
    assert any(set(h.get("missing", [])) & {"remittance", "failed"} for h in hits[1:])     # says what a hit lacks
    q = svc.t_search(AGENT, "how do I fix the billing portal remittance that failed")[0]   # a question
    assert q["path"] == "stories/answer.md" and set(q["matched"]) == {"billing", "portal", "remittance", "failed"}
    assert hits[0]["heading"] == "Statement download for the billing portal"   # the section with most words
    assert {a["heading"] for a in hits[0]["also"]} == {"Steps", "Result"}


def test_search_prefers_a_word_as_written_over_one_sharing_its_stem(env):
    """Porter stems 'general' and 'generated' alike; pages that only have 'general' rank below the page that says
    'generated', at any limit."""
    pages = {f"ledger/g{i}.md": f"# General ledger reports {i}\n\n## General\n\n" + "general ledger reports " * 5
             + "\n" for i in range(12)}
    pages["reports/empty.md"] = "# Scheduled jobs\n\n## Output\n\nThe nightly reports were generated empty.\n"
    _seed_pages(env, pages)
    svc = env["svc"]
    for limit in (1, 5, 10):
        assert svc.t_search(AGENT, "generated reports", limit=limit)[0]["path"] == "reports/empty.md"
    assert (as_written("generated") and '"general"' not in as_written("generated")
            and '"generates"' in as_written("generated"))
    assert '"universal"' not in as_written("universe") and '"contact"' in as_written("contacts")
    assert as_written("apps-1") is None and as_written("ddns.py") is None


def test_search_in_a_large_store_leaves_common_words_out(env, monkeypatch):
    """Over Index.LARGE sections, a word in most sections neither ranks nor costs a pass; a query of nothing
    else still finds pages, by bm25. A quoted stop word counts, and so does a word that is rare as written though
    its stem is everywhere ('configured' among pages that say 'configure')."""
    monkeypatch.setattr(Index, "LARGE", 0)
    pages = {f"parts/w{i}.md": f"# Widget {i}\n\nA widget part to configure.\n" for i in range(30)}
    pages["parts/sprocket.md"] = "# Sprocket\n\nThe widget sprocket fits the frame, configured.\n"
    _seed_pages(env, pages)
    svc = env["svc"]
    hit = svc.t_search(AGENT, "widget sprocket")[0]
    assert hit["path"] == "parts/sprocket.md" and hit["matched"] == ["sprocket"]
    only = svc.t_search(AGENT, "widget")
    assert len(only) == 10 and "matched" not in only[0]
    assert svc.t_search(AGENT, 'sprocket "the"')[0]["matched"] == ["sprocket", "the"]
    assert svc.t_search(AGENT, "configured sprocket")[0]["matched"] == ["configured", "sprocket"]
    assert "matched" not in svc.t_search(AGENT, "configure")[0]           # common as written: left out
    many = " ".join(f"zz{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(70))
    assert svc.t_search(AGENT, f"sprocket {many}")[0]["path"] == "parts/sprocket.md"   # past 62 words: no error


def test_search_or_alternatives_and_the_page_word_indexes_follow_changes(env):
    """`a OR b` is one slot that either word fills; the per-page word indexes follow edits and deletes."""
    pages = {"notes/us.md": "# Color palette\n\nThe color palette for charts.\n",
             "notes/uk.md": "# Colour palette\n\nThe colour palette for charts.\n",
             **{f"notes/p{i}.md": f"# Palette {i}\n\n" + "palette " * 9 + "\n" for i in range(6)}}
    _seed_pages(env, pages)
    svc, idx = env["svc"], env["svc"].index
    hits = svc.t_search(AGENT, "colour OR color palette")
    assert {h["path"] for h in hits[:2]} == {"notes/us.md", "notes/uk.md"}
    assert hits[0]["matched"] == ["colour OR color", "palette"]
    pages_with = lambda t, w: idx.db.execute(f"SELECT count(*) FROM {t} WHERE {t} MATCH ?", (f'"{w}"',)).fetchone()[0]
    written = lambda w: pages_with("pgx", w)
    assert written("colour") == 1 and pages_with("pg", "colours") == 1
    r = svc.t_read(AGENT, "ws", "notes/uk.md")["revision"]
    r = svc.t_edit(OWNER, "ws", "notes/uk.md", "The colour palette", "The shade palette", r)["revision"]
    assert written("colour") == 1                                          # the title still has it
    svc.t_delete(OWNER, "ws", "notes/uk.md", r)
    assert written("colour") == 0 and written("shade") == 0 and pages_with("pg", "colour") == 0
    assert pages_with("pg", "palette") == pages_with("pgx", "palette") == 7


def test_search_by_filters_alone(env):
    """Look a page up by an ID field without guessing its words."""
    svc, seed = env["svc"], env["seed"]
    (seed / "tickets").mkdir()
    (seed / "tickets/a.md").write_text("---\ntitle: VPN drops\nnumber: S-114294\naliases: [vpn, wireguard]\n---\n\n# VPN\n")
    (seed / "tickets/b.md").write_text("---\ntitle: Printer\nnumber: S-114295\n---\n\n# Printer\n")
    (seed / "tickets/c.md").write_text("---\ntitle: Old ID\nnumber: 114294\n---\n\n# Numeric\n")
    commit_all(seed, "tickets"); sh("git", "push", "-q", "origin", "HEAD:main", cwd=seed)
    svc.sync_all()
    hit = lambda **kw: [h["path"] for h in svc.t_search(AGENT, kw.pop("query", ""), **kw)]
    assert hit(filters={"number": "S-114294"}) == ["tickets/a.md"]
    assert hit(query="x", filters={"number": "S-114294"}) == ["tickets/a.md"]          # no searchable words
    assert hit(filters={"aliases": "wireguard"}) == ["tickets/a.md"]                   # one of a list
    assert hit(filters={"number": "114294"}) == ["tickets/c.md"]                       # a YAML number
    assert sorted(hit(path="tickets/", filters={"number": ["S-114294", "S-114295"]})) == ["tickets/a.md",
                                                                                           "tickets/b.md"]
    with pytest.raises(StoreError, match="empty query: give words .* or narrow without words"):
        svc.t_search(AGENT, "x")


def test_search_refuses_filter_for_filters(env):
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    server, base = serve(env["svc"])
    try:
        async def go():
            http = httpx.AsyncClient(headers={"Authorization": "Bearer tok-agent"}, timeout=30)
            async with Client(streamable_http_client(base + "/mcp", http_client=http)) as c:
                slip = await c.call_tool("search", {"filter": {"type": "service"}})   # refused, not run unfiltered
                r = await c.call_tool("search", {"filters": {"type": "service"}})
                return slip, r.is_error, json.loads(r.content[0].text)
        slip, err, out = asyncio.run(go())
        assert slip.is_error and "unknown argument 'filter'; search takes: query, stores, filters," in \
            slip.content[0].text
        assert not err and [h["path"] for h in out["hits"]] == ["notes/traefik.md"]
    finally:
        server.should_exit = True


def test_first_sync_runs_behind_a_live_listener(env, tmp_path, caplog):
    """A large store's first sync can take minutes. The listener is up meanwhile: /livez 200, /healthz and /status
    503 "syncing" with progress, tools say how long to wait; once indexed, everything is served."""
    import logging
    gate = threading.Event()

    class SlowStore(Store):
        def ensure_clone(self):
            gate.wait(20)
            super().ensure_clone()
    big = tmp_path / "big"
    sh("git", "init", "-q", "-b", "main", str(big))
    for i in range(600):
        (big / f"p{i:03d}.md").write_text(f"---\nnumber: S-{i}\n---\n\n# Page {i}\n")
    commit_all(big)
    slow = SlowStore("big", tmp_path / "svc-big" / "big", str(big))
    svc = Service({"big": slow, "ws": env["ws"]}, env["svc"].auth)        # big first: the others need not wait
    svc.index.CHUNK = 100
    seen = []
    svc.index_refresh = svc.index.refresh

    def spy(store, full=False, progress=None):
        def p(done, total):
            progress(done, total)
            if store.name == "big":
                seen.append((done, total, svc.index.head("big"), svc.status()["stores"]["big"].get("indexed")))
        return svc.index_refresh(store, full, p if progress else None)
    svc.index.refresh = spy
    server, base = serve(svc)
    t = threading.Thread(target=svc.sync_all)
    with caplog.at_level(logging.INFO, logger="workspace-mcp"):
        t.start()
        deadline = time.time() + 10
        while not (svc.index.head("ws") and slow.health.get("phase")) and time.time() < deadline:
            time.sleep(0.05)
        assert httpx.get(base + "/livez").status_code == 200
        h = httpx.get(base + "/healthz")
        assert h.status_code == 503 and h.text.startswith("syncing\nsyncing: big: cloning, "), h.text
        st = httpx.get(base + "/status")
        assert st.status_code == 503 and st.json()["phase"] == "syncing" and st.json()["stores"]["big"]["phase"] == "cloning"
        with pytest.raises(StoreError, match=r"store big is still syncing \(cloning, \d+ s so far\); retry in 30 s"):
            svc.t_list(AGENT, "big")
        assert svc.t_search(AGENT, "MQTT", stores=["ws"])                 # a store that is ready is served
        assert next(x for x in svc.t_stores(AGENT) if x["store"] == "big")["syncing"].startswith("store big is still")
        gate.set()
        t.join(30)
    assert [x[:2] for x in seen] == [(0, 600), (100, 600), (200, 600), (300, 600), (400, 600), (500, 600), (600, 600)]
    assert all(x[2] is None for x in seen)          # no indexed HEAD until the end: a crash midway rebuilds
    assert seen[3][3] == 300                         # /status showed the progress
    assert any("sync big: indexed 600 of 600 files" in r.message for r in caplog.records)
    assert httpx.get(base + "/healthz").text == "ok" and httpx.get(base + "/status").json()["phase"] == "ready"
    assert len(svc.t_list(AGENT, "big")) == 600
    server.should_exit = True


def test_a_failed_first_sync_is_reported_not_waited_for(env, tmp_path):
    bad = Store("bad", tmp_path / "svc-bad" / "bad", str(tmp_path / "missing.git"))
    svc = Service({"bad": bad, "ws": env["ws"]}, env["svc"].auth)
    svc.sync_all()
    entry = next(x for x in svc.t_stores(AGENT) if x["store"] == "bad")
    assert "syncing" not in entry and entry["error"].startswith("store bad is not available: its first sync failed")
    ok, problems = svc.health()
    assert not ok and problems[0].startswith("bad: no good sync for ever") and svc.status()["phase"] == "ready"
    with pytest.raises(StoreError, match="first sync failed"):
        svc.t_list(AGENT, "bad")


def discover(url, token="tok-agent"):
    meta = {"io.modelcontextprotocol/clientInfo": {"name": "pytest", "version": "1"},
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {}}
    r = httpx.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": meta}},
                   headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
                            "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "server/discover"})
    return r.json()["result"]["instructions"]


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
def test_new_clients_get_changed_rules_without_a_restart(env, mode):
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    svc = env["svc"]
    push_owner_change(env, {"store.yaml": MANIFEST.format(rules="handbook/operating-rules.md"),
                            "handbook/operating-rules.md": RULES, "handbook/conventions.md": CONVENTIONS})
    server, base = serve(svc)
    url = base + "/mcp"

    def instructions() -> str:
        if mode == "legacy":
            async def go():
                http = httpx.AsyncClient(headers={"Authorization": "Bearer tok-agent"}, timeout=30)
                async with Client(streamable_http_client(url, http_client=http), mode=mode) as c:
                    return c.instructions
            return asyncio.run(go())
        # 2026-07-28 clients fetch instructions with server/discover. SDK 2.3's Client.discover() answers from a
        # local placeholder rather than asking the server, so send the request as a real client does.
        return discover(url)

    assert "Delete the backup you made" in instructions()
    push_owner_change(env, {"handbook/operating-rules.md": RULES.replace("Delete the backup", "Drop the backup")})
    assert "Drop the backup you made" in instructions()
    server.should_exit = True


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
def test_mcp_over_http(env, mode, caplog):
    """Both protocol generations from one server: 2025-era (initialize, Mcp-Session-Id) and 2026-07-28 (stateless).
    The 2026 client comes through a gateway that names the user and run; the legacy one holds a direct token, so
    its X-Agent-Run header is ignored."""
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.types import Implementation
    svc = env["svc"]
    server, base = serve(svc)
    url = base + "/mcp"
    assert httpx.post(url, json={}).status_code == 401
    assert httpx.post(url, json={}, headers={"Authorization": "Bearer tok-gw", "X-Workspace-User": "a b"}
                      ).status_code == 400
    assert httpx.get(f"{base}/healthz").text == "ok" and httpx.get(f"{base}/livez").text == "ok"
    caplog.set_level(logging.INFO, logger="workspace-mcp.audit")

    async def go():
        if mode == "legacy":
            hdrs = {"Authorization": "Bearer tok-agent", "X-Agent-Run": "forged~000000"}
        else:
            hdrs = {"Authorization": "Bearer tok-gw", "X-Workspace-User": "alice@corp.example",
                    "X-Agent-Run": "gw-run-1"}
        http = httpx.AsyncClient(headers=hdrs, timeout=30)
        async with Client(streamable_http_client(url, http_client=http), mode=mode,
                          client_info=Implementation(name=f"probe-{mode}", version="1")) as s:
            names = {t.name for t in (await s.list_tools()).tools}
            assert names == {"stores", "search", "read", "list", "edit", "create", "delete", "history", "revert",
                             "reviews"}
            edit_schema = next(t for t in (await s.list_tools()).tools if t.name == "edit").input_schema
            assert "old" in edit_schema["properties"] and "old_string" not in edit_schema["properties"]
            got = await s.call_tool("read", {"store": "ws", "path": "notes/mqtt.md", "heading": "Status"})
            rv = json.loads(got.content[0].text)["revision"]
            e = await s.call_tool("edit", {"store": "ws", "path": "notes/mqtt.md", "old_string": "listens on 1883",
                                           "new_string": "listens on 1883/tcp", "revison": rv})
            assert e.is_error and ("unknown arguments 'new_string', 'old_string', 'revison'; edit takes: revision, "
                                   "store, path, old, new") in e.content[0].text   # refused, not dropped
            e = await s.call_tool("edit", {"store": "ws", "path": "notes/mqtt.md", "old": "listens on 1883",
                                           "new": "listens on 1883/tcp", "revision": rv, "run": "agent-run-1"})
            assert not e.is_error, e.content
            rv2 = json.loads(e.content[0].text)["revision"]
            e2 = await s.call_tool("edit", {"store": "ws", "path": "notes/mqtt.md", "revision": rv2, "edits": [
                {"old": "Mosquitto", "new": "Eclipse Mosquitto"}, {"old": "ingress VIP", "new": "VIP"}]})
            assert not e2.is_error, e2.content
            hits = await s.call_tool("search", {"query": "mosquitto ingress", "filters": {"status": ["running"]}})
            assert json.loads(hits.content[0].text)["hits"][0]["path"] == "notes/mqtt.md"
            svc.t_edit(OWNER, "ws", "notes/mqtt.md", "router must", "router must still",
                       env["ws"].read_raw("notes/mqtt.md")[1])            # someone else edits in between
            bad = await s.call_tool("edit", {"store": "ws", "path": "notes/mqtt.md", "old": "listens on 1883/tcp",
                                             "new": "x", "revision": rv})
            assert bad.is_error and "your old text isn't in the version you named" in bad.content[0].text
            ap = await s.call_tool("edit", {"store": "ws", "path": "notes/mqtt.md", "append": "- checked",
                                            "revision": rv})
            got = json.loads(ap.content[0].text) if not ap.is_error else {}
            assert got.get("revision") and any("router must still" in x for x in got["added_since"]), ap.content
            un = await s.call_tool("edit", {"store": "ws", "path": "notes/mqtt.md", "unappend": got["append_id"]})
            assert not un.is_error and json.loads(un.content[0].text)["removed"] == 1, un.content
            bad = await s.call_tool("edit", {"store": "ws", "path": "handbook/rules.md", "old": "x", "new": "y",
                                             "revision": rv})
            assert bad.is_error and "protected" in bad.content[0].text
    asyncio.run(go())
    log_ = remote_log(env["bare"], "%an|%(trailers:key=Client,valueonly,separator=%x2c)|"
                      "%(trailers:key=Session,valueonly,separator=%x2c)|R:%(trailers:key=Run,valueonly,separator=%x2c)")
    assert log_[0].split("|")[1] == log_[1].split("|")[1] == f"probe-{mode}"      # the unappend, the append
    log_ = log_[2:]
    assert log_[0].startswith("owner|pytest|")
    author, client, session, _ = log_[1].split("|")
    assert client == f"probe-{mode}"
    assert bool(session) == (mode == "legacy")   # only 2025-era clients have a session
    runs = [l.split("|R:")[1] for l in log_[1:3]]
    if mode == "legacy":
        assert author == "agent-test" and re.fullmatch(r"agent-run-1~[0-9a-f]{6}", runs[1]) and runs[0] == ""
    else:
        assert author == "alice@corp.example" and runs == ["gw-run-1", "gw-run-1"]   # gateway header used as is
        via = [x for x in remote_log(env["bare"], "%ae|%(trailers:key=Via,valueonly)") if x.strip()]
        assert via[0] == via[1] == via[3] == "alice@corp.example|gw" and via[2].startswith("owner@")
    lines = [json.loads(r.getMessage()) for r in caplog.records if r.name == "workspace-mcp.audit"]
    edits = [l for l in lines if l["tool"] == "edit"]
    assert not edits[0]["ok"] and edits[0]["error"].startswith("unknown arguments")      # audited like any refusal
    edits = edits[1:]
    assert edits[0]["ok"] and edits[0]["store"] == "ws" and edits[0]["path"] == "notes/mqtt.md" and edits[0]["commit"]
    assert not edits[-1]["ok"] and "protected" in edits[-1]["error"]
    search = [l for l in lines if l["tool"] == "search"][0]
    assert set(search["phases"]) == {"wait", "match", "coverage", "snippet", "links"}   # ms per phase
    server.should_exit = True


def call_tools(url, client, calls, token="tok-agent"):
    """Call tools as one 2025-era client session named `client`; returns each result's parsed JSON."""
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.types import Implementation

    async def go():
        http = httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30)
        async with Client(streamable_http_client(url, http_client=http), mode="legacy",
                          client_info=Implementation(name=client, version="1")) as c:
            out = []
            for tool, args in calls:
                r = await c.call_tool(tool, args)
                assert not r.is_error, r.content
                out.append(json.loads(r.content[0].text))
            return out
    return asyncio.run(go())


def test_rules_come_with_the_first_call_of_any_tool(env):
    """Some clients drop server instructions (Copilot CLI keeps them only for allowlisted servers), so a full
    store's rules also come back with a caller and client's first call, whichever tool it is."""
    svc = env["svc"]
    push_owner_change(env, {"store.yaml": MANIFEST.format(rules="handbook/operating-rules.md"),
                            "handbook/operating-rules.md": RULES, "handbook/conventions.md": CONVENTIONS})
    assert "Delete the backup you made" in svc.instructions                     # both: still in the instructions
    server, base = serve(svc)
    url = base + "/mcp"
    first, second = call_tools(url, "copilot-cli", [("search", {"query": "mosquitto"}), ("search", {"query": "x1"})])
    assert "Delete the backup you made" in first["store_rules"] and first["hits"]
    assert "store_rules" not in second
    for tool, args in [("stores", {}), ("list", {"store": "ws"}), ("read", {"store": "ws", "path": "notes/mqtt.md"})]:
        env["svc"].touched.clear()
        assert "Pages open with" in call_tools(url, "copilot-cli", [(tool, args)])[0]["store_rules"], tool
    assert "store_rules" not in call_tools(url, "copilot-cli", [("stores", {})])[0]
    assert "store_rules" in call_tools(url, "another-client", [("stores", {})])[0]
    server.should_exit = True


@pytest.mark.parametrize("delivery", ["instructions", "first-call"])
def test_rules_delivery_setting(env, delivery):
    svc = env["svc"]
    svc.rules_delivery = delivery
    push_owner_change(env, {"store.yaml": MANIFEST.format(rules="handbook/operating-rules.md"),
                            "handbook/operating-rules.md": RULES, "handbook/conventions.md": CONVENTIONS})
    in_instructions = "Delete the backup you made" in svc.instructions
    from_a_call = "store_rules" in svc.with_rules(AGENT, [], {})
    assert (in_instructions, from_a_call) == ((True, False) if delivery == "instructions" else (False, True))
    if delivery == "first-call":
        assert "- ws (workspace): Platform systems and services\n  Its conventions and rules come back with your " \
               "first tool call." in svc.instructions
    with pytest.raises(ValueError):
        Service({}, {"a": "b"}, rules_delivery="sometimes")


def test_health_status_and_metrics(env):
    svc, ws = env["svc"], env["ws"]
    server, base = serve(svc)
    assert httpx.get(f"{base}/healthz").status_code == 200
    st = httpx.get(f"{base}/status").json()
    assert st["stores"]["ws"]["files"] == 3 and st["stores"]["ws"]["sync_age_s"] is not None
    assert "workspace_up 1" in httpx.get(f"{base}/metrics").text
    ws.health["sync_ok"] = time.time() - 3600                       # sync stopped an hour ago
    r = httpx.get(f"{base}/healthz")
    assert r.status_code == 503 and "ws: no good sync for" in r.text
    assert httpx.get(f"{base}/livez").status_code == 200              # the process itself is fine
    ws.health.update(sync_ok=time.time(), push_failed=time.time(), push_error="denied")
    assert "ws: last push failed, other (denied)" in httpx.get(f"{base}/healthz").text
    m = httpx.get(f"{base}/metrics").text
    assert "workspace_up 0" in m and 'workspace_store_push_failing{store="ws"} 1' in m
    server.should_exit = True


def test_review_requests_list_until_a_person_marks_them_done(env, monkeypatch, capsys):
    """Changes apply at once ("undo, not review"); an agent can still ask a person to look at one."""
    from workspace import cli
    svc, ws = env["svc"], env["ws"]
    ws.web_base = "https://git.example/org/kb"
    a = Identity("agent-test", "claude-code", run="mqtt-port~abc123")
    e = svc.t_edit(a, "ws", "notes/mqtt.md", "listens on 1883", "listens on 8883", rev(ws, "notes/mqtt.md"),
                   review="Is 8883 right? The broker moved to TLS")
    assert e["review"]["key"] == "mqtt-port~abc123" and "/compare/" in e["review"]["compare"]
    svc.t_create(a, "ws", "notes/tls.md", "# TLS\n")                           # same run, no new request
    svc.t_create(OWNER, "ws", "notes/unrelated.md", "# U\n")                    # not part of any request
    lone = svc.t_create(SOMEONE, "ws", "notes/lone.md", "# Lone\n", review="new page; right folder?")
    assert lone["review"]["key"] == lone["commit"]                              # no run: the commit is the key
    with pytest.raises(StoreError, match="one line"):
        svc.t_create(SOMEONE, "ws", "notes/long.md", "# L\n", review="x" * 300)
    svc.t_create(AGENT, "ws", "handbook/new-rule.md", "# New rule\n", propose=True)  # an open proposal
    r = svc.t_reviews(OWNER, "ws")
    req = {q["key"]: q for q in r["requests"]}
    q = req["mqtt-port~abc123"]
    assert q["who"] == "agent-test" and q["notes"] == ["Is 8883 right? The broker moved to TLS"]
    assert [p["path"] for p in q["pages"]] == ["notes/mqtt.md", "notes/tls.md"] and len(q["commits"]) == 2
    assert q["pages"][0]["url_latest"] == "https://git.example/org/kb/blob/main/notes/mqtt.md"
    assert [p["branch"] for p in r["proposals"]] == ["propose/agent-test-" + r["proposals"][0]["branch"][-6:]]
    server, base = serve(svc)
    monkeypatch.setenv("WS_URL", base + "/mcp")
    monkeypatch.setenv("WS_TOKEN", "tok-owner")
    cli.main(["reviews", "--store", "ws"])
    out = capsys.readouterr().out
    assert "check: Is 8883 right?" in out and "2 request(s), 1 proposal(s)" in out
    cli.main(["reviews", "--store", "ws", "--done", "mqtt-port~abc123"])
    assert "marked mqtt-port~abc123 reviewed" in capsys.readouterr().out
    assert [q["key"] for q in svc.t_reviews(OWNER, "ws")["requests"]] == [lone["commit"]]
    assert remote_log(env["bare"], "%an|%s|%(trailers:key=Reviewed,valueonly)")[0] == \
        "owner|Review done: mqtt-port~abc123|mqtt-port~abc123"
    with pytest.raises(StoreError, match="no open review request"):
        svc.t_reviews(OWNER, "ws", done="mqtt-port~abc123")
    server.should_exit = True


# ---- CLI ---------------------------------------------------------------------------------------------------------

def test_cli_lists_and_reverts_a_run_over_mcp(env, monkeypatch, capsys):
    from workspace import cli
    svc, ws = env["svc"], env["ws"]
    a = Identity("agent-test", "claude-code", run="bad-task~abcdef")
    svc.t_edit(a, "ws", "notes/mqtt.md", "Mosquitto", "WRONG", rev(ws, "notes/mqtt.md"))
    svc.t_create(a, "ws", "notes/junk.md", "# Junk\n")
    server, base = serve(svc)
    monkeypatch.setenv("WS_URL", base + "/mcp")
    monkeypatch.setenv("WS_TOKEN", "tok-owner")
    cli.main(["runs", "--store", "ws"])
    assert re.search(r"bad-task~abcdef\s+agent-test\s+2 commits", capsys.readouterr().out)
    cli.main(["revert", "--store", "ws", "--run", "bad-task~abcdef", "--yes"])
    assert "Will revert 2 commit(s)" in capsys.readouterr().out
    assert "WRONG" not in ws.read_raw("notes/mqtt.md")[0] and not (ws.path / "notes/junk.md").exists()
    assert remote_log(env["bare"], "%an|%s")[0] == "owner|Revert run bad-task~abcdef (2 commits)"
    server.should_exit = True


def test_cli_check_passes_against_a_healthy_service(env, monkeypatch, capsys):
    from workspace import cli
    server, base = serve(env["svc"])
    monkeypatch.setenv("WS_URL", base + "/mcp")
    monkeypatch.setenv("WS_TOKEN", "tok-agent")
    head = env["ws"].head()
    with pytest.raises(SystemExit) as e:
        cli.main(["check", "--store", "ws", "--write"])
    out = capsys.readouterr().out
    assert e.value.code == 0 and "all checks passed" in out and "FAIL" not in out, out
    assert subprocess.run(["git", "-C", str(env["ws"].path), "rev-list", "--count", f"{head}..HEAD"],
                          capture_output=True, text=True).stdout.strip() == "3"   # create, edit, revert
    assert not list((env["ws"].path / "_checks").glob("*.md"))
    monkeypatch.setenv("WS_TOKEN", "wrong")
    with pytest.raises(BaseException):
        cli.main(["check"])
    server.should_exit = True


def personal_store(tmp_path, monkeypatch):
    """A bare repo from the store template, and the environment of a person's own machine (no tokens)."""
    import shutil
    bare = tmp_path / "me.git"
    sh("git", "init", "-q", "--bare", "--initial-branch=main", str(bare))
    seed = tmp_path / "seed"
    sh("git", "clone", "-q", str(bare), str(seed))
    shutil.copytree(Path(__file__).parents[1] / "provision" / "store-template", seed, dirs_exist_ok=True)
    commit_all(seed, "New store"); sh("git", "push", "-q", "origin", "HEAD:main", cwd=seed)
    monkeypatch.setenv("WS_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parents[1]))
    for k in [k for k in os.environ if k.startswith(("WS_TOKEN", "WS_GATEWAY", "WS_JWT", "WS_STORES", "WS_USER"))]:
        monkeypatch.delenv(k)
    return bare


def check_stdio(bare, capsys, quoted=True):
    import sys
    from workspace import cli
    py = f'"{sys.executable}"' if quoted else sys.executable
    with pytest.raises(SystemExit) as done:
        cli.main(["check", "--write", "--stdio", f"{py} -m workspace.server --stdio --store me={bare}"])
    out = capsys.readouterr().out
    assert done.value.code == 0 and "all checks passed" in out and "/livez" not in out, out


def test_personal_instance_over_stdio(tmp_path, monkeypatch, capsys):
    """One person's own instance: launched by their MCP client over stdio, with no port, no token and no App.
    Writes are theirs (WS_USER here)."""
    bare = personal_store(tmp_path, monkeypatch)
    monkeypatch.setenv("WS_USER", "pat")
    check_stdio(bare, capsys)
    assert remote_log(bare, "%an <%ae>|%(trailers:key=Client,valueonly,separator=%x2c)|%s")[1].startswith(
        "pat <pat@workspace.invalid>|workspace-check|Edit")


def test_personal_instance_authors_as_git_user(tmp_path, monkeypatch, capsys):
    """Without WS_USER, commits carry the person's own git name and email, as their own commits do."""
    bare = personal_store(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[user]\n\tname = Pat Doe\n\temail = pat@example.org\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    check_stdio(bare, capsys, quoted=False)
    assert remote_log(bare, "%an <%ae>|%s")[1].startswith("Pat Doe <pat@example.org>|Edit")
    from workspace.server import local_author
    sh("git", "config", "user.name", "Pat at work", cwd=bare); sh("git", "config", "user.email", "pat@work.example", cwd=bare)
    assert local_author([str(bare)]) == ("Pat at work", "pat@work.example")
    assert local_author([str(tmp_path / "not-a-folder")]) == ("Pat Doe", "pat@example.org")


def test_a_read_only_store_says_why(env, tmp_path, monkeypatch, capsys):
    """A store without store.yaml (the template step skipped) is a mirror; check and writes say so and how to fix it."""
    import sys
    from workspace import cli
    bare = tmp_path / "plain.git"
    sh("git", "init", "-q", "--bare", "--initial-branch=main", str(bare))
    seed = tmp_path / "plain-seed"
    sh("git", "clone", "-q", str(bare), str(seed))
    (seed / "README.md").write_text("# Notes\n")
    commit_all(seed, "no template"); sh("git", "push", "-q", "origin", "HEAD:main", cwd=seed)
    monkeypatch.setenv("WS_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parents[1]))
    monkeypatch.setenv("WS_USER", "pat")
    with pytest.raises(SystemExit):
        cli.main(["check", "--write", "--stdio", "--", sys.executable, "-m", "workspace.server", "--stdio",
                  "--store", f"me={bare}"])
    out = capsys.readouterr().out
    assert ("FAIL  me is writable (for --write)  (store me is a mirror: it has no store.yaml, and a store without "
            "one is a read-only mirror. To make it writable, copy provision/store-template/ into the repo, or add a "
            "store.yaml with kind: workspace)") in out, out
    svc = env["svc"]
    with pytest.raises(StoreError, match=r"store docs is a mirror \(kind: mirror in store.yaml\).*set kind: workspace"):
        svc.t_create(SOMEONE, "docs", "x.md", "# X\n")
    assert next(x for x in svc.t_stores(AGENT) if x["store"] == "docs")["read_only"].startswith("store docs is a mirror")
    assert "read_only" not in next(x for x in svc.t_stores(AGENT) if x["store"] == "ws")


def test_stdio_command_forms():
    from workspace.cli import split_command, stdio_command
    assert split_command("'/opt/my py/bin/python' -m x") == ["/opt/my py/bin/python", "-m", "x"]
    argv = ["/opt/my py/bin/python", "-m", "workspace.server", "--stdio"]
    assert stdio_command("", ["--", *argv]) == argv                 # check --stdio -- CMD ARGS...


def test_revisions_hold_where_git_converts_line_endings(env, tmp_path, monkeypatch):
    """Git for Windows converts LF to CRLF on checkout (core.autocrlf=true); the service's clones must not, or a
    page's bytes on disk stop matching its blob and every edit looks stale."""
    home = tmp_path / "crlf-home"
    home.mkdir()
    (home / ".gitconfig").write_text("[core]\n\tautocrlf = true\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    ws = Store("ws2", tmp_path / "svc2" / "ws", str(env["bare"]))
    ws.ensure_clone()
    assert b"\r\n" not in (ws.path / "notes/mqtt.md").read_bytes()
    assert ws.read_raw("notes/mqtt.md")[1] == ws.git("rev-parse", "HEAD:notes/mqtt.md").strip()
    svc = Service({"ws": ws}, {"a": "b"})
    svc.sync_all()
    c = svc.t_create(SOMEONE, "ws", "notes/new.md", "# New\n\nline\n")
    assert c["revision"] == ws.read_raw("notes/new.md")[1] == ws.git("rev-parse", "HEAD:notes/new.md").strip()
    svc.t_edit(SOMEONE, "ws", "notes/new.md", "line", "LINE", c["revision"])     # a different run would be refused
    # an existing clone checked out with CRLF is rewritten when configured
    old = tmp_path / "old-clone"
    sh("git", "-c", "core.autocrlf=true", "clone", "-q", str(env["bare"]), str(old))
    assert b"\r\n" in (old / "notes/mqtt.md").read_bytes()
    Store("old", old, str(env["bare"])).configure()
    assert b"\r\n" not in (old / "notes/mqtt.md").read_bytes()


def test_the_service_says_where_it_runs_without_flock(tmp_path, monkeypatch):
    """The service runs on Linux or macOS; natively on Windows (no fcntl) it says to use Docker or WSL."""
    import builtins
    from workspace import server
    real_import = builtins.__import__
    monkeypatch.setattr(builtins, "__import__",
                        lambda name, *a, **k: (_ for _ in ()).throw(ImportError(name)) if name == "fcntl"
                        else real_import(name, *a, **k))
    with pytest.raises(SystemExit, match="On Windows, run it in Docker or WSL"):
        server.single_instance(tmp_path / "d")


def test_what_windows_clients_send_works(env):
    """The service runs on Linux; its clients and the people writing pages may be on Windows. What reaches the
    service from them is data: CRLF text in edits, appends and new pages, and backslash paths."""
    svc, ws = env["svc"], env["ws"]
    r = svc.t_read(AGENT, "ws", "notes\\mqtt.md")
    assert r["path"] == "notes/mqtt.md"
    e = svc.t_edit(AGENT, "ws", "notes\\mqtt.md", "## Status\r\n\r\nMosquitto", "## Status\r\n\r\nEclipse Mosquitto",
                   r["revision"])                                       # CRLF text on an LF page
    assert e["path"] == "notes/mqtt.md"
    svc.t_edit(AGENT, "ws", "notes\\mqtt.md", append="- one\r\n- two")
    data = (ws.path / "notes/mqtt.md").read_bytes()
    assert b"\r" not in data and b"## Status\n\nEclipse Mosquitto" in data and data.endswith(b"- one\n- two\n")
    svc.t_create(AGENT, "ws", "notes\\win.md", "\ufeff---\r\ntitle: Win\r\n---\r\n\r\n# Win\r\n\r\n- a\r\n")
    assert (ws.path / "notes/win.md").is_file()
    w = svc.t_read(AGENT, "ws", "notes/win.md")
    assert "\r" not in w["text"] and w["line_endings"].startswith("crlf")
    svc.t_edit(AGENT, "ws", "notes/win.md", "- a", "- a\n- b", w["revision"])
    svc.t_edit(AGENT, "ws", "notes/win.md", append="- c")
    assert (ws.path / "notes/win.md").read_bytes().endswith(b"- a\r\n- b\r\n- c\r\n")
    assert [h["title"] for h in svc.t_search(AGENT, "win", filters={"title": "Win"})] == ["Win"]


@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_garden_report(tmp_path, eol):
    from workspace.cli import garden
    put = lambda name, text: (tmp_path / name).write_bytes(text.replace("\n", eol).encode())
    put("a.md", '---\ntitle: A\nverified: "2020-01-01"\n---\n\nsee [b](b.md) and [gone](gone.md)\n')
    put("b.md", "no title here\n" + "x" * 3000)
    put("old.md", '---\ntitle: Old\nstatus: retired\nverified: "2020-01-01"\n---\n')
    issues = {(r["path"], r["issue"]) for r in garden(tmp_path, budget_kb=2)}
    assert issues == {("a.md", "stale"), ("a.md", "broken link"), ("b.md", "over budget"), ("b.md", "no title")}


def test_garden_flags_mixed_line_endings(tmp_path):
    from workspace.cli import garden
    (tmp_path / "m.md").write_bytes(b"---\r\ntitle: M\r\n---\r\n# M\nhalf and half\r\n")
    assert [(r["issue"], r["detail"]) for r in garden(tmp_path)] == [("mixed line endings",
                                                                        "4 CRLF and 1 LF line breaks")]


def test_garden_resolves_wikilinks(tmp_path):
    """Wiki exports link with [[Title]] and [[Title#Heading]], resolved by title, then alias, then file name."""
    from workspace.cli import garden
    (tmp_path / "ops").mkdir()
    (tmp_path / "ops/backup-runbook.md").write_text('---\ntitle: "Backups: runbook"\naliases: [Restore]\n---\n\n'
                                                    "## Nightly job\n\nRuns at 02:00.\n")
    (tmp_path / "index.md").write_text("# Index\n\n## Relations\n\n- [[Backups: runbook]]\n"
                                       "- [[Backups: runbook#Nightly job]]\n- [[backup-runbook#nightly-job|nightly]]\n"
                                       "- [[Restore]]\n- [[Backups: runbook#Weekly job]]\n- [[Nowhere]]\n")
    issues = {(r["issue"], r["detail"]) for r in garden(tmp_path) if r["path"] == "index.md"}
    assert issues == {("unresolved wikilink", "[[Nowhere]]"),
                      ("wikilink to a missing heading", "[[Backups: runbook#Weekly job]] -> ops/backup-runbook.md")}


def test_search_finds_backlinks(env):
    svc = env["svc"]
    push_owner_change(env, {
        "notes/a.md": "# A\n\nDepends on the [broker](mqtt.md#status).\n",
        "notes/sub/b.md": "# B\n\nSee [[MQTT broker]] for the port.\n",
        "notes/c.md": "# C\n\nSee [[mqtt]] too.\n",
        "d.md": "# D\n\nAnd [up](notes/../notes/mqtt.md).\n",
        "notes/e.md": "# E\n\nNo links, but mentions the MQTT broker.\n"})
    back = {h["path"] for h in svc.t_search(AGENT, "", links_to="notes/mqtt.md")}
    assert back == {"notes/a.md", "notes/sub/b.md", "notes/c.md", "d.md"}
    assert {h["path"] for h in svc.t_search(AGENT, "port", links_to="notes/mqtt.md")} == {"notes/sub/b.md"}
    with pytest.raises(StoreError, match="empty query"):
        svc.t_search(AGENT, "")


def wiki_export(root):
    """A small markdown-with-frontmatter export, as an Obsidian vault or a wiki's export.zip looks."""
    (root / "Projects").mkdir(parents=True)
    (root / "Projects.md").write_text("---\nid: 17\nslug: projects\ntitle: Projects\n"
                                      "last_verified: 2026-03-04T10:20:00Z\n---\n\n# Projects\n\nAll of them.\n")
    (root / "Projects/Billing.md").write_text("---\ntitle: Billing\nupdated: 2026/1/9\npermalink: /b\n---\n\n"
                                              "::: warning\nOld system.\n:::\n\nSee [[Projects]] and "
                                              "{{embed page=42}}.\n")
    (root / "Projects/creds.md").write_text("# Creds\n\nServer=sql01;Database=x;User Id=svc;Password=" +
                                            "Hunter2Hunter2!;\n")
    (root / "Projects/diagram.png").write_bytes(b"\x89PNG")
    (root / ".obsidian").mkdir()
    (root / ".obsidian/app.json").write_text("{}")


def test_import_plan_reads_crlf_frontmatter(tmp_path):
    """An export saved on Windows: CRLF (and a BOM) still give the frontmatter its renames and drops. Imported
    pages are written with LF, like the rest of the import."""
    from workspace.cli import prepare_import
    (tmp_path / "x.md").write_bytes("\ufeff---\r\nid: 9\r\ntitle: X\r\nlast_verified: 2026-03-04T10:20:00Z\r\n---\r\n"
                                    "\r\n# X\r\n".encode())
    plan = prepare_import(tmp_path, {"last_verified": "verified"}, {"id"})
    assert plan["pages"]["x.md"] == "---\ntitle: X\nverified: '2026-03-04'\n---\n\n# X\n"


def test_import_a_wiki_export_as_one_run(env, tmp_path, monkeypatch, capsys):
    import zipfile
    from workspace import cli
    svc, ws = env["svc"], env["ws"]
    src = tmp_path / "export"
    wiki_export(src)
    zpath = tmp_path / "export.zip"
    with zipfile.ZipFile(zpath, "w") as z:
        for f in src.rglob("*"):
            z.write(f, f.relative_to(src).as_posix())
    server, base = serve(svc)
    monkeypatch.setenv("WS_URL", base + "/mcp")
    monkeypatch.setenv("WS_TOKEN", "tok-owner")
    args = ["import", str(zpath), "--store", "ws", "--into", "wiki", "--map", "last_verified=verified",
            "--drop", "id,slug,permalink"]
    cli.main(args + ["--dry-run"])
    out = capsys.readouterr().out
    assert "folder page   Projects.md -> Projects/index.md" in out
    assert "Projects/Billing.md: ':::' block (first at line 6)" in out and "{{macro}}" in out
    assert "NOT IMPORTED  Projects/creds.md: looks like it holds a secret (connection string password)" in out
    assert "skipped       Projects/diagram.png: not markdown" in out and ".obsidian" not in out
    assert "2 page(s) to import into ws/wiki, 1 held back for secrets, 1 skipped" in out
    assert not (ws.path / "wiki").exists()                                    # a dry run writes nothing
    cli.main(args + ["--yes"])
    out = capsys.readouterr().out
    run = re.search(r"as run (import-\d+~[0-9a-f]{6})", out).group(1)
    index = ws.read_raw("wiki/Projects/index.md")[0]
    assert index.startswith("---\ntitle: Projects\nverified: '2026-03-04'\n---\n") and "slug" not in index
    billing = ws.read_raw("wiki/Projects/Billing.md")[0]
    assert "updated: '2026-01-09'" in billing and "permalink" not in billing and "::: warning" in billing
    assert svc.t_history(OWNER, "ws", limit=1)[0]["run"] == run                 # one commit for the import
    cli.main(["revert", "--store", "ws", "--run", run, "--yes"])               # undone as a unit
    assert not (ws.path / "wiki").exists()
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("../evil.md", "# Evil\n")
    with pytest.raises(SystemExit, match="outside the import folder"):
        cli.main(["import", str(bad), "--store", "ws", "--dry-run"])
    server.should_exit = True


def test_create_many_pages_in_one_commit(env):
    svc, ws = env["svc"], env["ws"]
    a = Identity("agent-test", "pytest", run="bulk~abc123")
    before = len(remote_log(env["bare"]))
    r = svc.t_create(a, "ws", None, None, files=[
        {"path": "bulk/a.md", "content": "# A"}, {"path": "bulk/b.md", "content": "# B\n"},
        {"path": "notes/mqtt.md", "content": "# exists"}, {"path": "handbook/x.md", "content": "# X"},
        {"path": "bulk/a.md", "content": "# again"}, {"path": "bulk/key.md", "content": "AKIA" + "ABCDEFGHIJKLMNOP"},
        {"path": "bulk/c.txt", "content": "no"}])
    assert [c["path"] for c in r["created"]] == ["bulk/a.md", "bulk/b.md"]
    assert {x["path"]: x["error"].split(":")[0] for x in r["refused"]} == {
        "notes/mqtt.md": "notes/mqtt.md already exists; read it and use edit".split(":")[0],
        "handbook/x.md": "handbook/x.md is protected", "bulk/a.md": "named twice in this call",
        "bulk/key.md": "refused", "bulk/c.txt": "bad path 'bulk/c.txt'"}
    assert len(remote_log(env["bare"])) == before + 1 and remote_log(env["bare"])[0].endswith("|Create 2 pages")
    assert [f["path"] for f in svc.index.listing("ws", "bulk/")] == ["bulk/a.md", "bulk/b.md"]
    with pytest.raises(StoreError, match="nothing created"):
        svc.t_create(a, "ws", None, None, files=[{"path": "bulk/a.md", "content": "# A"}])
    svc.t_revert(a, "ws", undo_run="bulk~abc123")
    assert not (ws.path / "bulk").exists()


def test_import_of_500_pages_is_a_few_commits(env, tmp_path, monkeypatch, capsys):
    from workspace import cli
    src = tmp_path / "big"
    for i in range(500):
        (src / f"space/{i // 50:02d}").mkdir(parents=True, exist_ok=True)
        (src / f"space/{i // 50:02d}/page-{i}.md").write_text(f"---\ntitle: Page {i}\n---\n\n# Page {i}\n\nBody {i}.\n")
    server, base = serve(env["svc"])
    monkeypatch.setenv("WS_URL", base + "/mcp")
    monkeypatch.setenv("WS_TOKEN", "tok-owner")
    before = len(remote_log(env["bare"]))
    t0 = time.monotonic()
    cli.main(["import", str(src), "--store", "ws", "--batch", "200", "--yes"])
    took = time.monotonic() - t0
    out = capsys.readouterr().out
    assert "imported 500 page(s)" in out and len(remote_log(env["bare"])) - before == 3 and took < 20, (out, took)
    run = re.search(r"as run (import-\d+~[0-9a-f]{6})", out).group(1)
    cli.main(["revert", "--store", "ws", "--run", run, "--yes"])
    assert not (env["ws"].path / "space").exists()
    server.should_exit = True


def test_from_env_registry_instance_and_auth(env, tmp_path, monkeypatch):
    from workspace.server import from_env
    reg = tmp_path / "reg" / "stores"
    reg.mkdir(parents=True)
    (reg / "ws.yaml").write_text(f"repo: {env['bare']}\n")
    (reg / "hr-notes.yaml").write_text(f"repo: {env['bare']}\ninstance: hr\n")       # another instance's store
    monkeypatch.setenv("HOME", os.environ["HOME"])           # from_env points HOME at the data dir; restore it after
    for k in [k for k in os.environ if k.startswith("WS_")]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("WS_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("WS_KEY_DIR", str(tmp_path))
    monkeypatch.setenv("WS_REGISTRY", str(tmp_path / "reg"))
    monkeypatch.setenv("WS_GATEWAY_TOKEN_LITELLM", "tok-gw")
    monkeypatch.setenv("WS_SYNC_SECONDS", "30")
    svc, hosts = from_env()
    svc.sync_all()
    assert list(svc.stores) == ["ws"] and svc.health_max_age == 300 and "localhost:*" in hosts
    assert svc.auth.describe() == {"direct": [], "gateways": ["litellm"], "jwt": None}
    assert (tmp_path / "data/index/index.sqlite").exists() and svc.t_read(SOMEONE, "ws", "notes/mqtt.md")
    monkeypatch.setenv("WS_INSTANCE", "hr")
    svc2, _ = from_env()
    svc2.reload_registry()
    assert list(svc2.stores) == ["hr-notes"]
    monkeypatch.setenv("WS_INSTANCE", "team-a")                # no entry names it: an empty instance is unhealthy
    svc4, _ = from_env()
    svc4.sync_all()
    ok, problems = svc4.health()
    assert not svc4.stores and not ok and problems == [
        "no stores configured for instance 'team-a': the registry has 2 entries, for instance(s) default, hr "
        "(WS_INSTANCE is also the registry filter: an entry needs `instance: team-a`)"]
    monkeypatch.setenv("WS_INSTANCE", "hr")
    monkeypatch.delenv("WS_GATEWAY_TOKEN_LITELLM")
    (tmp_path / "reg" / "callers").mkdir()                       # the registry's caller files are a way in
    (tmp_path / "reg" / "callers" / "pat.yaml").write_text("token_sha256: " + "a" * 64 + "\n")
    svc3, _ = from_env()
    svc3.sync_all()
    assert svc3.auth.describe()["direct"] == ["pat"]
    monkeypatch.delenv("WS_REGISTRY")
    with pytest.raises(SystemExit, match="no way in"):
        from_env()


def test_store_template_is_valid_and_a_broken_manifest_is_reported(env):
    import yaml
    root = Path(__file__).resolve().parents[1] / "provision"
    for f in list(root.rglob("*.yaml")) + list(root.rglob("*.yml")):
        yaml.safe_load(f.read_text())
    push_owner_change(env, {"store.yaml": "kind: workspace\npurpose: one: two\n"})
    st = {s["store"]: s for s in env["svc"].t_stores(AGENT)}
    assert "not valid YAML (line 2)" in st["ws"]["error"] and st["docs"]["kind"] == "mirror"


def test_changed_in_place():
    from workspace.store import changed_in_place
    assert changed_in_place("| ITEM-5 | Fifth row text |", "| ITEM-5 | Fifth row, done |")
    assert not changed_in_place("| ITEM-5 | Fifth row text |", "| ITEM-9 | Something else |")   # pipes don't count
    assert not changed_in_place("| a | Fifth row text |", "| b | Something else |")
    assert changed_in_place("| a | Fifth row text |", "| a | Fifth row text, done |")
    assert changed_in_place("- para", "- para (edited)") and not changed_in_place("- para", "- other stuff here")
    assert changed_in_place("- see [doc](ops/backup.md)", "- read [the doc](ops/backup.md) first")


def test_a_call_without_a_store_uses_the_only_one_or_says_which(env, monkeypatch):
    """Round 16: edit unappend='<id>' without store returned "no store None; stores: ['team']"."""
    svc, ws = env["svc"], env["ws"]
    assert len(svc.stores) > 1
    names = ", ".join(sorted(svc.stores))
    with pytest.raises(StoreError, match=re.escape(f"give store= (one of: {names})")):
        svc.t_read(AGENT, None, "notes/mqtt.md")
    with pytest.raises(StoreError, match=re.escape(f"no store 'nope': give store= one of: {names}")):
        svc.t_list(AGENT, "nope")
    r = svc.t_edit(AGENT, "ws", "notes/mqtt.md", append="- mine")
    u = svc.t_edit(AGENT, None, None, unappend=r["append_id"])       # the commit says which store
    assert u["store"] == "ws" and "- mine" not in ws.read_raw("notes/mqtt.md")[0]
    monkeypatch.setattr(svc, "stores", {"ws": ws})                    # an instance serving one store
    assert svc.t_read(AGENT, None, "notes/mqtt.md")["store"] == "ws"
    r = svc.t_edit(AGENT, None, "notes/mqtt.md", append="- again")
    assert svc.t_edit(AGENT, None, None, unappend=r["append_id"])["store"] == "ws"


def test_the_store_template_matches_the_documented_store_yaml():
    """Round 17: docs/operations.md demoted archived pages; the template a store is made from didn't."""
    import yaml
    root = Path(__file__).parents[1]
    doc = (root / "docs/operations.md").read_text()
    documented = yaml.safe_load(doc.split("### store.yaml", 1)[1].split("```yaml\n", 1)[1].split("```", 1)[0])
    template = yaml.safe_load((root / "provision/store-template/store.yaml").read_text())
    assert template["search"]["demote"] == documented["search"]["demote"]
    assert template["search"]["meta_fields"] == documented["search"]["meta_fields"]



def test_tool_definitions_stay_small(env, monkeypatch):
    """Clients that load every schema up front pay for the tool definitions on every turn (about 7,700 tokens
    before 2.9). No aliases; a null optional parameter is still accepted."""
    import asyncio
    from workspace.server import BASE_INSTRUCTIONS, READ_INSTRUCTIONS, build_mcp, slim_schema
    svc = env["svc"]
    tools = asyncio.run(build_mcp(svc, ["localhost"]).list_tools())
    dump = json.dumps([t.model_dump(exclude_none=True) for t in tools])
    assert len(dump) < 6500 and len(BASE_INSTRUCTIONS) < 1700, (len(dump), len(BASE_INSTRUCTIONS))
    assert '"title"' not in dump and '"type": "null"' not in dump
    edit = next(t for t in tools if t.name == "edit")
    assert slim_schema({"properties": {"title": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None,
                                                 "title": "Title"}}}) == {"properties": {"title": {"type": "string"}}}
    r = svc.t_read(AGENT, "ws", "notes/mqtt.md", None, None, None)       # what a null argument becomes
    assert r["path"] == "notes/mqtt.md"
    monkeypatch.setattr(svc, "tools", "read")                               # WS_TOOLS=read
    names = {t.name for t in asyncio.run(build_mcp(svc, ["localhost"]).list_tools())}
    assert names == {"stores", "search", "read", "list"}
    assert "Change:" in BASE_INSTRUCTIONS and "Change:" not in READ_INSTRUCTIONS
    with pytest.raises(ValueError, match="tools must be one of all, read"):
        type(svc)(svc.stores, svc.auth, tools="none")



def test_append_without_a_read_still_finds_the_duplicate(env):
    """An append needs no read: without a revision, `similar` compares with the lines already in the section,
    so an agent that never read a 37 KB page still keeps the earliest copy."""
    svc, ws = env["svc"], env["ws"]
    rows = "".join(f"- ITEM-{i} filed, see [page](items/item-{i}.md)\n" for i in range(1, 400))
    svc.t_create(OWNER, "ws", "notes/board.md", "# Board\n\n## Items\n\n" + rows + "\n## Other\n\nx\n")
    a2 = Identity("agent-2", "pytest")
    r = svc.t_edit(a2, "ws", "notes/board.md", append="- ITEM-500 filed, see [page](items/item-500.md)",
                   heading="Items")
    assert "similar" not in r and "check" not in r                      # nothing like it: nothing to do
    r = svc.t_edit(AGENT, "ws", "notes/board.md", append="- ITEM-500 stalls on rotation", heading="Items")
    assert r["similar"] == ["- ITEM-500 filed, see [page](items/item-500.md)"]
    assert r["remove_mine_if_duplicate"] == r["append_id"] and r["check"].startswith("`similar` lists lines already")
    u = svc.t_edit(AGENT, "ws", "notes/board.md", unappend=r["append_id"])
    assert u["removed"] == 1 and ws.read_raw("notes/board.md")[0].count("ITEM-500") == 1
    svc.t_create(OWNER, "ws", "notes/events-log.md", "# Events\n\n- ITEM-500 filed\n")   # a log: never offered
    r = svc.t_edit(AGENT, "ws", "notes/events-log.md", append="- ITEM-500 filed")
    assert "similar" not in r and "check" not in r


def test_the_earliest_copy_and_log_lines_cannot_be_unappended(env):
    """2.9.x regression: the first filer re-read the page, saw a later copy of its line and unappended its own
    while the later filer removed theirs, so neither copy was left (12 of 23 unappends). The service refuses."""
    svc, ws = env["svc"], env["ws"]
    a1, a2 = Identity("agent-1", "pytest"), Identity("agent-2", "pytest")
    svc.t_create(OWNER, "ws", "notes/idx.md", "# Index\n\n- ITEM-1 older, unrelated\n")
    first = svc.t_edit(a1, "ws", "notes/idx.md", append="- ITEM-7 export stalls on token rotation")
    later = svc.t_edit(a2, "ws", "notes/idx.md", append="- ITEM-7 the export job stalls when the token rotates")
    assert later["similar"] == ["- ITEM-7 export stalls on token rotation"]
    with pytest.raises(StoreError, match=r"your line is the earliest copy: '- ITEM-7 the export job stalls"):
        svc.t_edit(a1, "ws", "notes/idx.md", unappend=first["append_id"])
    assert svc.t_edit(a2, "ws", "notes/idx.md", unappend=later["append_id"])["removed"] == 1   # the later goes
    rows = [x for x in ws.read_raw("notes/idx.md")[0].splitlines() if "ITEM-7" in x]
    assert rows == ["- ITEM-7 export stalls on token rotation"]                       # exactly one copy left
    lone = svc.t_edit(a1, "ws", "notes/idx.md", append="- ITEM-8 nothing like it")      # no duplicate: author's call
    assert svc.t_edit(a1, "ws", "notes/idx.md", unappend=lone["append_id"])["removed"] == 1
    svc.t_create(OWNER, "ws", "notes/events-log.md", "# Events\n\n- start\n")            # a log line: never
    e = svc.t_edit(a1, "ws", "notes/events-log.md", append="- 2026-12-14 A1 filed ITEM-7")
    with pytest.raises(StoreError, match="is a log: each line is its own entry"):
        svc.t_edit(a1, "ws", "notes/events-log.md", unappend=e["append_id"])
    assert svc.t_edit(a1, "ws", "notes/events-log.md", unappend=e["append_id"], remove_others=True)["removed"] == 1
