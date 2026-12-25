#!/usr/bin/env bash
# Build the image here, send it to the Docker VM and run it there.
# The VM only gets the image, docker-compose.yml and mediamtx.yml; its .env stays there.
#
#   ./deploy.sh           deploy the current commit of main
#   ./deploy.sh --force   deploy even if rooms are open (ends those parties)
set -euo pipefail
cd "$(dirname "$0")"

# Your own server details live in deploy.env, which git ignores
[ -f deploy.env ] && . ./deploy.env
VM="${DEPLOY_HOST:?Set DEPLOY_HOST in deploy.env, e.g. user@server}"
DIR="${DEPLOY_DIR:?Set DEPLOY_DIR in deploy.env, the folder on the server}"
URL="${DEPLOY_URL:?Set DEPLOY_URL in deploy.env, e.g. https://your-domain}"

[ -z "$(git status --porcelain)" ] || { echo "Uncommitted changes. Commit and push first."; exit 1; }
git fetch -q origin main
[ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] || { echo "This is not the same as main on GitHub. Pull or push first."; exit 1; }

check_rooms() {
  [ "${FORCE:-}" = 1 ] && return
  local rooms
  rooms=$(curl -fsS -m 5 "$URL/api/health" 2>/dev/null | grep -oE '"rooms":[0-9]+' | cut -d: -f2 || true)
  [ "${rooms:-0}" = 0 ] || { echo "$rooms open room(s). Deploying ends them. Wait, or use --force."; exit 1; }
}
[ "${1:-}" = "--force" ] && FORCE=1
check_rooms

VERSION=$(git rev-parse --short HEAD)
echo "Building $VERSION..."
docker compose build -q app
docker tag dj-site-app:latest "dj-site-app:$VERSION"

echo "Sending the image to $VM..."
docker save "dj-site-app:$VERSION" | ssh "$VM" docker load -q
scp -q docker-compose.yml mediamtx.yml "$VM:$DIR/"
check_rooms # a party may have started during the build

echo "Starting..."
ssh "$VM" bash -s "$DIR" "$VERSION" <<'REMOTE'
set -euo pipefail
cd "$1"
start() {
  docker compose up -d --no-build --force-recreate app mediamtx bgutil-provider 2>&1 | tail -3
  for _ in $(seq 45); do
    [ "$(docker inspect -f '{{.State.Health.Status}}' dj-site-app 2>/dev/null)" = healthy ] && return 0
    sleep 1
  done
  return 1
}
docker image inspect dj-site-app:latest >/dev/null 2>&1 && docker tag dj-site-app:latest dj-site-app:previous
docker tag "dj-site-app:$2" dj-site-app:latest
if start; then
  # Keep only the running version and the one before it
  docker rmi "dj-site-app:$2" >/dev/null
  docker image prune -f --filter label=app=dj-site >/dev/null
  echo "Running $2."
else
  docker logs --tail 20 dj-site-app
  echo "New version is not healthy."
  if docker image inspect dj-site-app:previous >/dev/null 2>&1; then
    docker tag dj-site-app:previous dj-site-app:latest
    start && echo "Went back to the previous version."
  fi
  exit 1
fi
REMOTE
docker rmi "dj-site-app:$VERSION" >/dev/null
curl -fsS -m 10 "$URL/api/health" && echo " <- $URL"
