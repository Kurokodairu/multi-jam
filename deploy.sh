#!/usr/bin/env bash
# Build the image here, send it to the Docker VM and run it there.
# The VM only gets the image, docker-compose.yml and mediamtx.yml; its .env stays there.
#
#   ./deploy.sh           deploy the current commit of main
#   ./deploy.sh --force   deploy even if rooms are open (ends those parties)
set -euo pipefail
cd "$(dirname "$0")"

FORCE=0
if [ $# -gt 1 ]; then
  echo "Usage: ./deploy.sh [--force]"
  exit 1
elif [ $# -eq 1 ]; then
  if [ "$1" = "--force" ]; then
    FORCE=1
  else
    echo "Unknown flag: $1 (usage: ./deploy.sh [--force])"
    exit 1
  fi
fi

# Your own server details live in deploy.env, which git ignores
[ -f deploy.env ] && . ./deploy.env
VM="${DEPLOY_HOST:?Set DEPLOY_HOST in deploy.env, e.g. user@server}"
DIR="${DEPLOY_DIR:?Set DEPLOY_DIR in deploy.env, the folder on the server}"
URL="${DEPLOY_URL:?Set DEPLOY_URL in deploy.env, e.g. https://your-domain}"

[ -z "$(git status --porcelain)" ] || { echo "Uncommitted changes. Commit and push first."; exit 1; }
git fetch -q origin main
[ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] || { echo "This is not the same as main on GitHub. Pull or push first."; exit 1; }

check_rooms() {
  [ "$FORCE" = 1 ] && return
  local resp rooms
  if ! resp=$(curl -fsS -m 5 "$URL/api/health" 2>/dev/null); then
    echo "Health check failed ($URL/api/health). Aborting (use --force to override)."
    exit 1
  fi
  rooms=$(printf '%s' "$resp" | grep -oE '"rooms"[[:space:]]*:[[:space:]]*[0-9]+' | grep -oE '[0-9]+$' || true)
  if [ -z "$rooms" ]; then
    echo "Could not parse room count from health response. Aborting (use --force to override)."
    exit 1
  fi
  [ "$rooms" = 0 ] || { echo "$rooms open room(s). Deploying ends them. Wait, or use --force."; exit 1; }
}
check_rooms

echo "Running backend tests..."
(cd server && PATH="$PWD/.venv/bin:$PATH" .venv/bin/pytest -q)

VERSION=$(git rev-parse --short HEAD)
trap 'docker rmi "dj-site-app:$VERSION" >/dev/null 2>&1 || true' EXIT

echo "Building $VERSION..."
docker compose build -q app
docker tag dj-site-app:latest "dj-site-app:$VERSION"

check_rooms # a party may have started during tests/build

echo "Sending the image to $VM..."
docker save "dj-site-app:$VERSION" | gzip -1 | ssh "$VM" 'gunzip | docker load -q'
scp -q docker-compose.yml "$VM:$DIR/docker-compose.yml.new"
scp -q mediamtx.yml "$VM:$DIR/mediamtx.yml.new"

echo "Starting..."
ssh "$VM" bash -s "$DIR" "$VERSION" "$FORCE" <<'REMOTE'
set -euo pipefail
cd "$1"
VERSION="$2"
FORCE="$3"
cleanup_new() { rm -f docker-compose.yml.new mediamtx.yml.new; }
trap cleanup_new EXIT

# Re-check room count right before recreate to close the image-transfer TOCTOU window
if [ "$FORCE" != 1 ]; then
  if resp=$(docker exec dj-site-app curl -fsS -m 3 http://127.0.0.1:8080/api/health 2>/dev/null); then
    rooms=$(printf '%s' "$resp" | grep -oE '"rooms"[[:space:]]*:[[:space:]]*[0-9]+' | grep -oE '[0-9]+$' || true)
    if [ -n "$rooms" ] && [ "$rooms" != 0 ]; then
      echo "$rooms open room(s) detected right before restart. Aborting (use --force to override)."
      exit 1
    fi
  fi
fi

sidecars_changed=0
if ! cmp -s docker-compose.yml docker-compose.yml.new 2>/dev/null || ! cmp -s mediamtx.yml mediamtx.yml.new 2>/dev/null; then
  sidecars_changed=1
fi

[ -f docker-compose.yml ] && cp docker-compose.yml docker-compose.yml.prev
[ -f mediamtx.yml ] && cp mediamtx.yml mediamtx.yml.prev
mv docker-compose.yml.new docker-compose.yml
mv mediamtx.yml.new mediamtx.yml

start() {
  local expected_img up_out running_img status
  expected_img=$(docker image inspect -f '{{.Id}}' dj-site-app:latest 2>/dev/null) || return 1
  if [ "$1" = 1 ]; then
    if ! up_out=$(docker compose up -d --no-build --force-recreate app mediamtx bgutil-provider 2>&1); then
      printf '%s\n' "$up_out"
      return 1
    fi
  else
    if ! up_out=$(docker compose up -d --no-build --no-deps --force-recreate app 2>&1); then
      printf '%s\n' "$up_out"
      return 1
    fi
  fi
  printf '%s\n' "$up_out" | tail -3
  for _ in $(seq 45); do
    running_img=$(docker inspect -f '{{.Image}}' dj-site-app 2>/dev/null || true)
    status=$(docker inspect -f '{{.State.Health.Status}}' dj-site-app 2>/dev/null || true)
    if [ "$running_img" = "$expected_img" ] && [ "$status" = healthy ]; then
      return 0
    fi
    sleep 1
  done
  return 1
}

docker image inspect dj-site-app:latest >/dev/null 2>&1 && docker tag dj-site-app:latest dj-site-app:previous
docker tag "dj-site-app:$VERSION" dj-site-app:latest
if start "$sidecars_changed"; then
  # Keep only the running version and the one before it
  docker rmi "dj-site-app:$VERSION" >/dev/null 2>&1 || true
  rm -f docker-compose.yml.prev mediamtx.yml.prev
  docker image prune -f --filter label=app=dj-site >/dev/null
  echo "Running $VERSION."
else
  docker logs --tail 20 dj-site-app || true
  echo "New version is not healthy. Rolling back..."
  [ -f docker-compose.yml.prev ] && mv docker-compose.yml.prev docker-compose.yml
  [ -f mediamtx.yml.prev ] && mv mediamtx.yml.prev mediamtx.yml
  if docker image inspect dj-site-app:previous >/dev/null 2>&1; then
    docker tag dj-site-app:previous dj-site-app:latest
    start "$sidecars_changed" && echo "Went back to the previous version."
  fi
  docker rmi "dj-site-app:$VERSION" >/dev/null 2>&1 || true
  exit 1
fi
REMOTE
curl -fsS -m 10 "$URL/api/health" && echo " <- $URL"
