#!/bin/sh
# e2e.sh STORE_DIR [WORKERS] — run the image (IMG, default workspace-mcp:dev) on a gen_prose.py store, then 1 and
# 8 MCP clients; prints the audit log's per-search ms and the memory of each process. Needs docker and the dev
# requirements. Build the image first: docker build -t workspace-mcp:dev .
set -e
STORE=$(cd "$1" && pwd); HERE=$(cd "$(dirname "$0")" && pwd); TOKEN=bench-local-only
docker rm -f wsbench >/dev/null 2>&1 || true
docker run -d --name wsbench -p 127.0.0.1:18089:8080 --tmpfs /data:uid=65534,gid=65534,size=2g \
  -v "$STORE":/src/b:ro -e WS_STORES="b=file:///src/b" -e WS_TOKEN_BENCH=$TOKEN -e WS_ALLOWED_HOSTS=127.0.0.1:18089 \
  ${2:+-e WS_SEARCH_WORKERS=$2} -e GIT_CONFIG_COUNT=1 -e GIT_CONFIG_KEY_0=safe.directory -e GIT_CONFIG_VALUE_0='*' \
  "${IMG:-workspace-mcp:dev}" >/dev/null
for i in $(seq 1 120); do curl -sf http://127.0.0.1:18089/healthz >/dev/null && break; sleep 2; done
for n in 1 8 8; do python "$HERE/e2e.py" http://127.0.0.1:18089/mcp $TOKEN "$STORE/queries.json" $n; done
docker logs wsbench 2>&1 | grep '"tool":"search"' | python3 -c "
import sys, json, statistics
r = [json.loads(l[l.index('{'):]) for l in sys.stdin]
for name, part in (('1 client', r[:64]), ('8 clients', r[64:128]), ('8 clients, again', r[128:192])):
    ms = sorted(x['ms'] for x in part)
    print(f'audit ms, {name}: median {statistics.median(ms)}  p90 {ms[int(len(ms) * .9)]}  max {ms[-1]}')
print('phases of the last search:', r[-1].get('phases'))"
docker exec wsbench sh -c 'for p in $(pgrep -f "spawn_main|python"); do echo "pid $p $(grep -E "^(Rss|Pss):" /proc/$p/smaps_rollup | tr -s " " | tr "\n" " ")"; done'
docker rm -f wsbench >/dev/null
