#!/usr/bin/env bash
set -euo pipefail

fixture=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
probe_files=(automatic_env/{__init__.py,probe.py,android_probe.py,zepp.py})
zepp_sources=(automatic_env/zepp/{app.js,app.json,demo.mjs,demo.test.mjs,package.json,package-lock.json})
zepp_sources+=(automatic_env/zepp/{page/index.js,assets/balance/icon.png})
image='python:3.12.16-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2'
mode=${1:-}
case "$mode" in
  zepp|android|zepp-renderer) ;;
  *) echo "Usage: $0 {zepp|android|zepp-renderer} [new-output-directory]" >&2; exit 2 ;;
esac
if [[ $# -gt 2 ]]; then
  exit 2
fi
if [[ $# -eq 2 ]]; then
  mkdir -- "$2"
  output=$(cd -- "$2" && pwd)
else
  output=$(mktemp -d /tmp/viberr-trial-report.XXXXXXXX)
fi
scratch=$(mktemp -d /tmp/viberr-trial-build.XXXXXXXX)
network=${scratch##*/}
cache=$scratch/cache.tar

cleanup() {
  docker rm -f "$network-fetch" "$network-build" >/dev/null 2>&1 || :
  docker network rm "$network" >/dev/null 2>&1 || :
  rm -rf -- "$scratch"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

run_probe() {
  local name=$1 memory=$2 cpus=$3 network_mode=$4
  shift 4
  docker run --rm -i --name "$network-$name" --network "$network_mode" --platform linux/amd64 \
    --read-only --cap-drop ALL --security-opt no-new-privileges:true --user 1000:1000 \
    --memory "$memory" --memory-swap "$memory" --pids-limit 128 --cpus "$cpus" \
    --ulimit nofile=512:512 --tmpfs /workspace:rw,nosuid,nodev,exec,size=2048m,mode=1777 \
    --tmpfs /tmp:rw,nosuid,nodev,exec,size=128m,mode=1777 \
    --entrypoint /bin/sh "$image" -ec "$@"
}

if ! docker image inspect "$image" >/dev/null 2>&1; then
  docker pull --platform linux/amd64 "$image" >&2
fi
docker network create "$network" >/dev/null
case "$mode" in
  zepp)
    tar -C "$fixture" -cf - "${probe_files[@]}" automatic_env/zepp/package-lock.json |
      run_probe fetch 512m 1 "$network" '
        mkdir /workspace/fixture
        tar -xf - -C /workspace/fixture
        cd /workspace/fixture
        python -B -m automatic_env.probe zepp-fetch /workspace/fixture/automatic_env/zepp
      ' >"$cache" 2>"$output/zepp-fetch.json"
    for phase in first repeated; do
      {
        tar -C "$fixture" -cf - "${probe_files[@]}" "${zepp_sources[@]}"
        cat "$cache"
      } | run_probe build 8g 2 none '
        mkdir /workspace/fixture
        tar --ignore-zeros -xf - -C /workspace/fixture
        mv /workspace/fixture/cache /workspace/cache
        cd /workspace/fixture
        python -B -m automatic_env.probe zepp-build /workspace/fixture/automatic_env/zepp
      ' >"$output/zepp-$phase.json" 2>"$output/zepp-$phase.log"
    done
    ;;
  *)
    # shellcheck disable=SC2016 # The child shell receives the probe mode as its first argument.
    tar -C "$fixture" -cf - "${probe_files[@]}" |
      run_probe fetch 512m 1 "$network" '
        mkdir /workspace/fixture
        tar -xf - -C /workspace/fixture
        cd /workspace/fixture
        python -B -m automatic_env.probe "$1" /workspace/fixture
      ' shell "$mode" >"$output/$mode.json" 2>"$output/$mode.log"
    ;;
esac
printf '%s\n' "$output"
