#!/bin/bash
# Starts a JCode IDE image as uid 1000 with an empty project folder, the way the generator runs it, and checks
# that it serves the patched workbench. Used by the IDE image workflows before an image is pushed.
#
# usage: image/smoke-test.sh code-server|code-server-vnc <image>
set -euo pipefail

kind=${1:-} image=${2:-}
name="jcode-smoke-$kind-$$"
case "$kind" in
  code-server)
    docker run --detach --rm --name "$name" --user 1000:1000 \
      --publish 127.0.0.1::8080 \
      --tmpfs /home/coder/project:uid=1000,gid=1000 \
      "$image" --bind-addr 0.0.0.0:8080 --auth none --disable-workspace-trust /home/coder/project >/dev/null
    ;;
  code-server-vnc)
    docker run --detach --rm --name "$name" --user 1000:1000 \
      --publish 127.0.0.1::8080 --publish 127.0.0.1::6080 \
      --tmpfs /home/coder/project:uid=1000,gid=1000 \
      --env 'CODE_SERVER_EXTRA_ARGS=--disable-workspace-trust /home/coder/project' \
      "$image" >/dev/null
    ;;
  *)
    echo "usage: $0 code-server|code-server-vnc <image>" >&2
    exit 2
    ;;
esac
cleanup() {
  local rc=$?
  if [ "$rc" -ne 0 ]; then
    docker logs "$name" 2>&1 | tail -n 50
  fi
  docker stop "$name" >/dev/null 2>&1 || true
}
trap cleanup EXIT

port() {
  docker port "$name" "$1/tcp" | head -n 1 | sed 's/.*://'
}

wait_for() {
  for _ in $(seq 1 60); do
    if curl --fail --silent --output /dev/null "$1"; then
      return 0
    fi
    sleep 2
  done
  echo "no answer from $1" >&2
  return 1
}

ide="http://127.0.0.1:$(port 8080)"
wait_for "$ide/healthz"
# Both patches from image/extension-policy are in the workbench page.
page=$(curl --fail --silent "$ide/?folder=/home/coder/project")
grep -q 'workbench.js?jcode-policy=' <<<"$page"
grep -q 'jcode-notice.js?jcode-notice=' <<<"$page"
# Tools the courses use.
docker exec "$name" gcc --version >/dev/null
docker exec "$name" gdb --version >/dev/null
docker exec "$name" python3 --version >/dev/null

if [ "$kind" = code-server-vnc ]; then
  wait_for "http://127.0.0.1:$(port 6080)/vnc.html"
  docker exec "$name" nc -z 127.0.0.1 5901 2>/dev/null
fi

test "$(docker inspect --format '{{.State.Running}}' "$name")" = true
echo "$kind smoke test passed: $image"
