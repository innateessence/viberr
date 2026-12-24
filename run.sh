#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
case "${1:-}" in
  --stop) exec docker compose down ;;
  --build|"") ;;
  *) echo 'Usage: ./run.sh [--build|--stop]' >&2; exit 2 ;;
esac
export VIBERR_WORKER_BASE_IMAGE=${VIBERR_WORKER_BASE_IMAGE:-viberr-worker-base:local}
docker build --target worker-base --tag "$VIBERR_WORKER_BASE_IMAGE" .
VIBERR_WORKER_BASE_IMAGE_ID=$(docker image inspect "$VIBERR_WORKER_BASE_IMAGE" --format '{{.Id}}')
export VIBERR_WORKER_BASE_IMAGE_ID
docker compose build
worker_base_after=$(docker image inspect "$VIBERR_WORKER_BASE_IMAGE" --format '{{.Id}}') || exit $?
[[ $worker_base_after == "$VIBERR_WORKER_BASE_IMAGE_ID" ]] || { echo 'Worker toolchain image changed during build.' >&2; exit 1; }
VIBERR_RUNNER_IMAGE_ID=''
VIBERR_WORKER_IMAGE_ID=''
image_listing=$(docker compose config --images) || exit $?
while IFS= read -r image; do
  selected=$(docker image inspect "$image" --format '{{index .Config.Labels "io.viberr.role"}} {{.Id}}' 2>/dev/null) || continue
  case "$selected" in
    'runner '*)
      [[ -z $VIBERR_RUNNER_IMAGE_ID ]] || { echo 'More than one runner image was selected.' >&2; exit 1; }
      VIBERR_RUNNER_IMAGE_ID=${selected#runner }
      ;;
    'worker '*)
      [[ -z $VIBERR_WORKER_IMAGE_ID ]] || { echo 'More than one worker image was selected.' >&2; exit 1; }
      VIBERR_WORKER_IMAGE_ID=${selected#worker }
      ;;
  esac
done <<< "$image_listing"
[[ -n $VIBERR_RUNNER_IMAGE_ID ]] || { echo 'Build the registered runner image first.' >&2; exit 1; }
[[ -n $VIBERR_WORKER_IMAGE_ID ]] || { echo 'Build the registered worker image first.' >&2; exit 1; }
export VIBERR_RUNNER_IMAGE_ID VIBERR_WORKER_IMAGE_ID
exec docker compose up -d --wait
