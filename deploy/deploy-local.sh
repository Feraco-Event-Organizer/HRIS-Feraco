#!/usr/bin/env bash
# Build the HRIS images on this laptop and ship them to the VPS, so the VPS never
# runs `next build` (it pegs CPU and RAM on the 2 GB droplet next to Sales CRM).
#
# Usage (Git Bash, from the repo root, after `git push`):
#   deploy/deploy-local.sh             # backend + frontend
#   deploy/deploy-local.sh backend     # only one
#   deploy/deploy-local.sh frontend
#
# The images are built from the pushed commit (git archive), not from the working
# tree, so they match what the VPS checks out. NEXT_PUBLIC_* are read from the
# VPS .env (they are baked into the frontend at build time).
set -euo pipefail

VPS="${VPS:-root@143.198.95.209}"
APP_DIR="${APP_DIR:-/opt/hris-feraco}"
PROJECT=hris-feraco   # compose project name on the VPS = image prefix

services=("$@")
[ ${#services[@]} -eq 0 ] && services=(backend frontend)
for s in "${services[@]}"; do
  case "$s" in backend|frontend) ;; *) echo "Unknown service: $s" >&2; exit 1 ;; esac
done

cd "$(git rev-parse --show-toplevel)"

git fetch --quiet HRIS-Feraco main
commit=$(git rev-parse HRIS-Feraco/main)
if [ "$(git rev-parse HEAD)" != "$commit" ]; then
  echo "HEAD is not HRIS-Feraco/main. Push first (or check out main)." >&2
  exit 1
fi
echo "Deploying ${commit:0:7}: ${services[*]}"

images=()
for s in "${services[@]}"; do
  tag="$PROJECT-$s:latest"
  args=()
  if [ "$s" = frontend ]; then
    while IFS= read -r line; do
      args+=(--build-arg "$line")
    done < <(ssh "$VPS" "grep -E '^NEXT_PUBLIC_(API_URL|RECRUITMENT_URL)=' $APP_DIR/.env")
  fi
  echo "Building $tag"
  git archive --format=tar "$commit:$s" \
    | docker build --platform linux/amd64 -t "$tag" "${args[@]}" -
  images+=("$tag")
done

echo "Uploading ${images[*]}"
docker save "${images[@]}" | gzip -1 | ssh "$VPS" 'gunzip | docker load'

echo "Restarting on the VPS"
ssh "$VPS" "cd $APP_DIR && git pull --ff-only --quiet && git log --oneline -1 \
  && docker compose up -d --no-build ${services[*]} && docker image prune -f >/dev/null"

echo "Waiting for the API"
for _ in $(seq 1 40); do
  code=$(curl -s -o /dev/null -w '%{http_code}' https://hris.feraco.co.id/api/auth/me/ || true)
  [ "$code" = 403 ] && break
  sleep 3
done
web=$(curl -s -o /dev/null -w '%{http_code}' https://hris.feraco.co.id/login || true)
echo "api=$code (403 = up) web=$web (200 = up)"
[ "$code" = 403 ] && [ "$web" = 200 ]
