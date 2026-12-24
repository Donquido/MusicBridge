#!/usr/bin/env bash
set -euo pipefail

image="musicbridge-smoke:$(cat /proc/sys/kernel/random/uuid)"
container=""
cleanup() {
  if [[ -n "$container" ]]; then
    docker rm -fv "$container" >/dev/null
  fi
  docker image rm "$image" >/dev/null
}

labels=()
if [[ -n "${1:-}" ]]; then
  [[ ${GITHUB_SHA:-} =~ ^[0-9a-f]{40}$ ]] || { echo "Expected a full Git SHA" >&2; exit 1; }
  labels=(
    --label "org.opencontainers.image.source=https://github.com/Donquido/MusicBridge"
    --label "org.opencontainers.image.revision=$GITHUB_SHA"
    --label "org.opencontainers.image.created=$(date -u +%FT%TZ)"
  )
fi
# GitHub signs the pushed manifest separately with actions/attest.
docker build --provenance=false "${labels[@]}" -t "$image" .
trap cleanup EXIT
export ENCRYPTION_KEY
ENCRYPTION_KEY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32) + "=")')
container=$(docker create --network none --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /data:rw,uid=10001,gid=10001,mode=0750 \
  -e ENCRYPTION_KEY "$image")
unset ENCRYPTION_KEY
docker start "$container" >/dev/null

timeout 60s docker exec -i "$container" python - <<'PY'
import json
import re
import time
from urllib.error import URLError
from urllib.request import urlopen


def get(path):
    with urlopen("http://127.0.0.1:8080" + path, timeout=3) as response:
        return response.headers.get_content_type(), response.read()


for _ in range(45):
    try:
        health = get("/health")[1]
        break
    except URLError:
        time.sleep(1)
else:
    raise SystemExit("Timed out waiting for /health")

assert json.loads(health)["status"] == "ok", "Unexpected health response"
mime, html = get("/")
assert mime == "text/html" and b'id="root"' in html, "Missing application HTML"
for ext, types in [("js", {"application/javascript", "text/javascript"}), ("css", {"text/css"})]:
    match = re.search(r'(?:src|href)="(/assets/[^"]+\.' + ext + r')"', html.decode())
    assert match, f"Missing {ext} reference"
    mime, data = get(match[1])
    assert mime in types and data.strip(), f"Invalid {ext} asset"
print("Health, HTML, JavaScript and CSS passed")
PY

# Only the trusted main job supplies an export directory. Never commit the
# running container: it has a temporary key and a migrated test database.
if [[ -n "${1:-}" ]]; then
  mkdir "$1"
  docker image save -o "$1/image.tar" "$image"
  (
    cd "$1"
    sha256sum image.tar > image.sha256
    docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}} {{json .RootFS.Layers}}' "$image" > identity
    printf '%s\n' "$image" > tag
  )
fi
