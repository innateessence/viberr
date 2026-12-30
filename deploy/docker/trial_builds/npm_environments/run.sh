#!/usr/bin/env bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../../.." && pwd)
image='python:3.12.16-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2'
scratch=$(mktemp -d /tmp/viberr-npm-fixture.XXXXXXXX)
network=${scratch##*/}
mode=${1:-}
trap 'docker network rm "$network" >/dev/null 2>&1 || :; rm -rf -- "$scratch"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ "$mode" != zeus && "$mode" != terser ]] || [[ $# -gt 2 ]]; then
  printf '%s\n' 'Usage: run.sh {zeus|terser} [verified MR01 cache archive]' >&2
  exit 2
fi
if ! docker image inspect "$image" >/dev/null 2>&1; then
  docker pull --platform linux/amd64 "$image" >&2
fi

archive=$scratch/cache.tar
origin=internal
if [[ $# -eq 2 ]]; then
  cp -- "$2" "$archive"
  origin=external
fi
tar -C "$root" -cf "$scratch/src.tar" viberr_executor deploy/docker/trial_builds/{automatic_env,npm_environments}
source_bytes=$(wc -c < "$scratch/src.tar")
docker network create "$network" >/dev/null

run_case() {
  local task_network=$1
  shift
  local restore=no
  if [[ -f "$archive" ]]; then restore=$origin; fi
  { cat "$scratch/src.tar"; if [[ -f "$archive" ]]; then cat "$archive"; fi; } |
    docker run --rm -i --network "$task_network" --pull=never --platform linux/amd64 --read-only \
      --user 1000:1000 --cap-drop ALL --security-opt no-new-privileges:true \
      --memory 2500m --memory-swap 2500m --pids-limit 128 --cpus 2 --ulimit nofile=512:512 \
      --env "VIBERR_FIXTURE_SOURCE_BYTES=$source_bytes" --env "VIBERR_FIXTURE_CACHE_ORIGIN=$restore" \
      --tmpfs /workspace:rw,nosuid,nodev,exec,size=1700m,mode=1777 \
      --tmpfs /tmp:rw,nosuid,nodev,noexec,size=128m,mode=1777 \
      --entrypoint /bin/bash "$image" -euc '
        cd /workspace
        head -c "$VIBERR_FIXTURE_SOURCE_BYTES" | tar -xf -
        if [[ "$VIBERR_FIXTURE_CACHE_ORIGIN" != no ]]; then
          python -B -m deploy.docker.trial_builds.npm_environments.fixture \
            restore-cache /workspace/cache /workspace "$VIBERR_FIXTURE_CACHE_ORIGIN"
        fi
        if [[ "$1" == zeus-fetch ]]; then
          python -B -m deploy.docker.trial_builds.automatic_env.probe \
            zepp-fetch /workspace/deploy/docker/trial_builds/automatic_env/zepp
        elif [[ "$1" == node-fetch ]]; then
          mkdir -p cache/packuments
          python -B -m deploy.docker.trial_builds.npm_environments.fixture \
            node /workspace/cache /workspace/test >&2
          tar -cf - cache
        else
          mkdir -p cache/packuments
          action=$1
          shift
          python -B -m deploy.docker.trial_builds.npm_environments.fixture \
            "$action" /workspace/cache /workspace/test "$@" >&2
          case "$action" in metadata|archives|resolve) tar -cf - cache ;; esac
        fi
      ' fixture "$@"
}

advance_cache() {
  run_case "$@" > "$scratch/next.tar"
  mv -- "$scratch/next.tar" "$archive"
  origin=internal
}

case "$mode" in
  zeus)
    if [[ ! -f "$archive" ]]; then advance_cache "$network" zeus-fetch; fi
    run_case none zeus
    ;;
  terser)
    if [[ ! -f "$archive" ]]; then advance_cache "$network" node-fetch; fi
    for variant in initial changed; do
      rounds=0
      while :; do
        advance_cache none resolve "$variant"
        if tar -tf "$archive" | grep -Fx 'cache/needed.json' >/dev/null; then
          if (( rounds >= 12 )); then
            printf '%s\n' 'npm fixture exceeded the metadata round limit.' >&2
            exit 1
          fi
          advance_cache "$network" metadata
          rounds=$((rounds + 1))
        else
          break
        fi
      done
      advance_cache "$network" archives "$variant"
      run_case none build "$variant"
    done
    ;;
esac
