#!/bin/bash
# Runs the README's quick start as written, in a temporary folder, on a free port, and passes if `check --write`
# does. Usage: tests/quickstart.sh [desktop]
#   desktop: the container user doesn't own the bind mounts, as on Docker Desktop (git's safe.directory check).
# Needs docker, git, openssl and uv. Builds the image as workspace-mcp:quickstart, or with IMAGE=<ref> pulls that
# published image instead (CI checks what it pushed). CHECK_PY=<python> runs the check without uv.
set -euo pipefail
cd "$(dirname "$0")/.."
BASE=$(mktemp -d); PORT=$(python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])')
NAME=kb-quickstart-$$
cleanup() {
  docker rm -f $NAME >/dev/null 2>&1 || true
  docker volume rm $NAME-data >/dev/null 2>&1 || true
  # The container's files may belong to another uid: remove them from inside the image.
  docker run --rm --user 0 --entrypoint rm -v "$BASE":/x workspace-mcp:quickstart -rf /x/data /x/seed /x/team.git \
    >/dev/null 2>&1 || true
  rm -rf "$BASE"
}
trap cleanup EXIT
awk '/^## Quick start/{f=1} /^## Deploying/{f=0} f' README.md | awk '/^   ```sh/{c=1;next} /^   ```/{c=0;next} c' \
  | sed -e 's/^   //' -e "s#/tmp/kb#$BASE#g" -e "s#127.0.0.1:8080#127.0.0.1:$PORT#g" -e "s#--name kb#--name $NAME#" -e "s#kb-data#$NAME-data#g" \
        -e 's#docker build -t workspace-mcp \.#docker build -q -t workspace-mcp:quickstart .#' \
        -e 's#^  workspace-mcp$#  workspace-mcp:quickstart#' -e 's#chown workspace-mcp #chown workspace-mcp:quickstart #' \
        -e '/^claude mcp add/d' \
        -e "s#^WS_URL=\\(.*\\) python -m#sleep 5; WS_URL=\\1 ${CHECK_PY:-uv run -q --no-project --with-requirements requirements.txt python} -m#" \
  > "$BASE/quickstart.sh"
if [ -n "${IMAGE:-}" ]; then
  sed -i "s#^docker build -q -t workspace-mcp:quickstart \.#docker pull -q $IMAGE\ndocker tag $IMAGE workspace-mcp:quickstart#" \
    "$BASE/quickstart.sh"
  grep -q "^docker pull" "$BASE/quickstart.sh"
fi
if [ "${1:-}" = desktop ]; then
  sed -i -e 's#--user "$(id -u):$(id -g)"#--user 4242:4242#' -e 's#"$(id -u):$(id -g)" /data#4242:4242 /data#' -e "s#^docker volume create \(.*\)#docker volume create \1 \&\& chmod -R a+rwX $BASE#" \
    "$BASE/quickstart.sh"
fi
grep -q "chmod -R a+rwX" "$BASE/quickstart.sh" || [ "${1:-}" != desktop ] || { echo "desktop: no hook"; exit 1; }
bash -e "$BASE/quickstart.sh" || { docker logs $NAME 2>&1 | tail -20; exit 1; }
