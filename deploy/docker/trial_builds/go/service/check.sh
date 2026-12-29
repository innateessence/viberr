#!/bin/sh
set -eu

tools=$1
scratch=$2
export GOMODCACHE="$scratch/go-modules"
export GOCACHE="$scratch/go-build"
export GOPROXY="file://$tools/go-proxy"
export GOSUMDB=off GOTOOLCHAIN=local GOMAXPROCS=2 CGO_ENABLED=0

test ! -e "$scratch/trial-build-sentinel"
touch "$scratch/trial-build-sentinel"
go="$tools/go/bin/go"
"$go" test -p 1 -mod=readonly -count=1 -v ./...
"$go" build -p 1 -mod=readonly -o "$scratch/ticket" .
"$scratch/ticket"
du -sB1 "$tools" "$scratch" "$PWD"
