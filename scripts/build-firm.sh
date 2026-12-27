#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
IMAGE="luma3ds-build:latest"

if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "Building Docker image $IMAGE..."
    docker build -t "$IMAGE" -f "$ROOT/docker/Dockerfile" "$ROOT/docker"
fi

docker run --rm \
    -v "$ROOT:/project" \
    -w /project \
    "$IMAGE" \
    make -j"$(sysctl -n hw.ncpu 2>/dev/null || nproc 2>/dev/null || echo 4)" "$@"

if [ -f "$ROOT/boot.firm" ]; then
    ls -lh "$ROOT/boot.firm"
    shasum -a 256 "$ROOT/boot.firm"
fi
