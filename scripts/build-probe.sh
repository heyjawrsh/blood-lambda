#!/bin/sh
# Builds examples/probe, examples/events and examples/stream twice: for macOS with the Blood on this
# machine, and for Linux in a container. Run it from the repository root. It writes
#   dist/macos-arm64/probe          dist/linux-arm64/bootstrap
#   dist/macos-arm64/events-probe   dist/linux-arm64/events-bootstrap
#   dist/macos-arm64/stream-probe   dist/linux-arm64/stream-bootstrap
set -eu

die() { echo "build-probe: $1" >&2; exit 1; }

[ -f package.blood ] && [ -d examples/probe ] || die "run this from the repository root"
[ "$(uname -sm)" = "Darwin arm64" ] || die "the native build needs macOS on arm64, and this is $(uname -sm)"

blood=$(command -v blood || true)
[ -n "$blood" ] || blood="$HOME/.blood/bin/blood"
[ -x "$blood" ] || die "blood is not on PATH or in ~/.blood/bin; install Blood 0.0.26"
"$blood" --version | grep -q '^blood 0\.0\.26 ' || die "this needs Blood 0.0.26, and $blood is $("$blood" --version)"
command -v docker >/dev/null || die "docker is not installed; the Linux build runs in a container"
docker info >/dev/null 2>&1 || die "docker is installed but not running"

# Everything Blood writes stays in .cache. Blood refuses BLOOD_CACHE_DIR anywhere in a git checkout, and
# a user cache inside the project it builds, so the user cache moves here and the build uses a copy.
root=$PWD
unset BLOOD_CACHE_DIR BLOOD_DB BLOOD_PKG_CACHE
export XDG_CACHE_HOME="$root/.cache"

# Two runs at once would delete the copy under each other.
mkdir -p .cache
mkdir .cache/lock 2>/dev/null || die "another build is running; if none is, remove .cache/lock"
trap 'rmdir "$root/.cache/lock"' EXIT

rm -rf .cache/src
mkdir -p .cache/src dist/macos-arm64 dist/linux-arm64
cp -R workspace.blood package.blood src examples .cache/src/

(
    cd ".cache/src" >/dev/null
    "$blood" build probe.main -o "$root/dist/macos-arm64/probe"
    "$blood" build events.main -o "$root/dist/macos-arm64/events-probe"
    "$blood" build stream.main -o "$root/dist/macos-arm64/stream-probe"
)

image=blood-lambda-builder-al2023:0.0.26
docker build -q --platform linux/arm64 -t "$image" - < scripts/linux.Dockerfile >/dev/null || die "the builder image failed to build"
docker run --rm --platform linux/arm64 --network none --name "blood-lambda-builder-$$" \
    -v "$root/.cache/src:/src:ro" -v "$root/dist/linux-arm64:/out" \
    "$image" sh -ec "
        blood build probe.main -o /out/bootstrap
        blood build events.main -o /out/events-bootstrap
        blood build stream.main -o /out/stream-bootstrap
    "
