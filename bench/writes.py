"""writes.py CODE_DIR — write contention with the workspace package in CODE_DIR, on a throwaway store whose remote
is DELAY seconds away (default 0.75; a git wrapper sleeps before each fetch and push). Clients re-read and retry
a refused write, as agents do. Prints tries and seconds per write for: 8 clients each editing its own section of
one page; 16 appending to a log with edit; 16 with append (versions from 2.5.0); 8 creating pages, with read
latency meanwhile; and two instances on one remote, 4 clients each, creating pages. POSIX only (the wrapper is a
shell script)."""
import inspect
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from workspace.auth import Auth  # noqa: E402
from workspace.server import Service  # noqa: E402
from workspace.store import Identity, Store, StoreError  # noqa: E402

tmp = Path(tempfile.mkdtemp(prefix="ws-writes-"))
shim = tmp / "bin" / "git"
shim.parent.mkdir()
shim.write_text(f'#!/bin/sh\nfor a in "$@"; do case "$a" in fetch|push) sleep {os.environ.get("DELAY", "0.75")}; '
                f'break;; esac; done\nexec {shutil.which("git")} "$@"\n')
shim.chmod(0o755)


def sh(*a, cwd=None):
    subprocess.run(a, cwd=cwd, check=True, capture_output=True)


bare, seed = tmp / "remote.git", tmp / "seed"
sh("git", "init", "-q", "--bare", "-b", "main", str(bare))
sh("git", "clone", "-q", str(bare), str(seed))
(seed / "store.yaml").write_text("name: ws\nkind: workspace\n")
(seed / "board.md").write_text("# Board\n\n" + "".join(f"## Team {i}\n\nstatus: open\n\n" for i in range(16)))
(seed / "log.md").write_text("# Log\n\n- start\n")
sh("git", "add", "-A", cwd=seed)
sh("git", "-c", "user.name=b", "-c", "user.email=b@invalid", "commit", "-qm", "seed", cwd=seed)
sh("git", "push", "-q", "origin", "main", cwd=seed)
os.environ["PATH"] = f"{shim.parent}{os.pathsep}{os.environ['PATH']}"
ws = Store("ws", tmp / "svc", str(bare))
ws.ensure_clone()
svc = Service({"ws": ws}, Auth(tokens={"bench": "bench"}))
svc.sync_all(full=True)


def who(i):
    return Identity(f"agent-{i}", "bench")


def run(n, write):
    tries, secs = [], []

    def client(i):
        k, t = 0, time.monotonic()
        while k < 30:
            k += 1
            try:
                write(i)
                break
            except StoreError as e:
                if "changed since" not in str(e) and "push refused" not in str(e):
                    raise
        tries.append(k)
        secs.append(time.monotonic() - t)
    threads = [threading.Thread(target=client, args=(i,)) for i in range(n)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return (f"tries median {statistics.median(tries):g} max {max(tries)}; seconds median "
            f"{statistics.median(secs):.1f} max {max(secs):.1f}")


def section(i):
    r = svc.t_read(who(i), "ws", "board.md", heading=f"Team {i}")["revision"]
    svc.t_edit(who(i), "ws", "board.md", "status: open", f"status: done {i}", r, heading=f"Team {i}")


def log_edit(i):
    r = svc.t_read(who(i), "ws", "log.md")
    no, last = [(int(a), b) for a, b in (x.split("\t", 1) for x in r["text"].split("\n")) if b.strip()][-1]
    svc.t_edit(who(i), "ws", "log.md", last, f"{last}\n- edit {i}", r["revision"], lines=str(no))


print("8 clients, each its own section of one page:", run(8, section))
print("16 clients appending to a log with edit:", run(16, log_edit))
if "append" in inspect.signature(svc.t_edit).parameters:
    print("16 clients appending with append:", run(16, lambda i: svc.t_edit(who(i), "ws", "log.md",
                                                                             append=f"- append {i}")))
reads, stop = [], threading.Event()


def reader():
    while not stop.is_set():
        t = time.monotonic()
        svc.t_read(who(99), "ws", "board.md")
        reads.append(time.monotonic() - t)


rt = threading.Thread(target=reader)
rt.start()
print("8 clients creating pages:", run(8, lambda i: svc.t_create(who(i), "ws", f"new-{i}-{time.time_ns()}.md",
                                                                  "# New\n")))
stop.set()
rt.join()
print(f"reads meanwhile: median {statistics.median(reads) * 1000:.0f} ms, max {max(reads) * 1000:.0f} ms")
ws2 = Store("ws", tmp / "svc2", str(bare))
ws2.ensure_clone()
svc2 = Service({"ws": ws2}, Auth(tokens={"bench": "bench"}))
svc2.sync_all(full=True)
outcome = {"created": 0, "refused": 0}


def two(i):
    try:
        (svc, svc2)[i % 2].t_create(who(i), "ws", f"two-{i}-{time.time_ns()}.md", "# Two\n")
        outcome["created"] += 1
    except StoreError as e:
        if "push refused" not in str(e):
            raise
        outcome["refused"] += 1                          # counted, not retried: what an agent would be told


t = time.monotonic()
for _ in range(3):
    th = [threading.Thread(target=two, args=(i,)) for i in range(8)]
    [x.start() for x in th]
    [x.join() for x in th]
print(f"two instances, 8 clients x 3 rounds creating pages: {outcome['created']} created, {outcome['refused']} "
      f"refused ('push refused'), {time.monotonic() - t:.0f} s; internal retries "
      f"{ws.health.get('push_races', 0) + ws2.health.get('push_races', 0)}")
shutil.rmtree(tmp, ignore_errors=True)
