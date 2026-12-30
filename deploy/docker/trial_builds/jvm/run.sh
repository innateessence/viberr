#!/usr/bin/env bash
set -euo pipefail

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../../.." && pwd)
image=${1:?Supply the immutable Docker checks image containing Python 3.12.}
if [[ $# -ne 1 ]]; then
  exit 2
fi
image=$(docker image inspect --format '{{.Id}}' "$image")
output=$(mktemp -d /tmp/viberr-jvm.XXXXXXXX)
name=${output##*/}

cleanup() {
  docker rm -f "$name-fetch" "$name-build" >/dev/null 2>&1 || :
  docker volume rm "$name" >/dev/null 2>&1 || :
  docker network rm "$name" >/dev/null 2>&1 || :
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

docker network create "$name" >/dev/null
docker volume create "$name" >/dev/null
printf '%s\n' "$output"

run_probe() {
  local role=$1 network=$2 mode=$3 phase=$4 memory=$5 space=$6
  docker run --rm -i --name "$name-$role" --pull=never --network "$network" \
    --read-only --user 10001:10001 --cap-drop ALL --security-opt=no-new-privileges \
    --memory "$memory" --memory-swap "$memory" --cpus 2 --pids-limit 128 \
    --tmpfs "/workspace:rw,nosuid,nodev,exec,size=$space,mode=1777" \
    --mount "type=volume,src=$name,dst=/tmp$mode" --entrypoint /bin/bash "$image" -euc '
      cd /workspace
      tar -xf -
      PYTHONDONTWRITEBYTECODE=1 python -m deploy.docker.trial_builds.jvm.probe "$1" < request.json
    ' bash "$phase"
}

mkdir "$output/input"
printf '[]\n' > "$output/input/request.json"
pack() {
  local role=$1
  local files=(viberr_executor deploy/docker/trial_builds/jvm/probe.py)
  if [[ $role == build ]]; then
    files+=(deploy/docker/trial_builds/jvm/fixture)
  fi
  tar -cf - -C "$repo" "${files[@]}" -C "$output/input" request.json
}

pack fetch | run_probe fetch "$name" '' acquire-toolchain 768m 256m 2>"$output/toolchain.log"
for phase in baseline candidate; do
  complete=0
  for round in {1..12}; do
    status=0
    pack build | run_probe build none ',readonly' "$phase" 2500m 1700m \
      >"$output/$phase-$round.json" 2>"$output/$phase-$round.log" || status=$?
    case "$status" in
      0)
        cat "$output/$phase-$round.json"
        complete=1
        break
        ;;
      10)
        cp "$output/$phase-$round.json" "$output/input/request.json"
        pack fetch | run_probe fetch "$name" '' acquire-maven 768m 256m \
          2>"$output/$phase-$round-fetch.log"
        ;;
      *) exit "$status" ;;
    esac
  done
  if [[ $complete == 0 ]]; then
    echo "$phase exceeded the offline Gradle resolution round limit." >&2
    exit 1
  fi
done
