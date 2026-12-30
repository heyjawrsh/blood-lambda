#!/bin/sh
# Builds compare/rust-probe twice: for macOS with the Rust on this machine, and for Linux in a container.
# Run it from the repository root. It writes
#   dist/macos-arm64/rust-probe     dist/linux-arm64/rust-bootstrap
set -eu

die() { echo "build-rust-probe: $1" >&2; exit 1; }

[ -f package.blood ] && [ -d compare/rust-probe ] || die "run this from the repository root"
[ "$(uname -sm)" = "Darwin arm64" ] || die "the native build needs macOS on arm64, and this is $(uname -sm)"
command -v cargo >/dev/null || die "cargo is not installed"
command -v docker >/dev/null || die "docker is not installed; the Linux build runs in a container"
docker info >/dev/null 2>&1 || die "docker is installed but not running"

# Everything Cargo writes stays in .cache. A compiler wrapper set for the whole machine is left out.
root=$PWD
export CARGO_HOME="$root/.cache/cargo" CARGO_TARGET_DIR="$root/.cache/rust-macos" RUSTC_WRAPPER="" CARGO_BUILD_RUSTC_WRAPPER=""
unset RUSTFLAGS CARGO_ENCODED_RUSTFLAGS CARGO_BUILD_TARGET

mkdir -p "$CARGO_HOME" dist/macos-arm64 dist/linux-arm64
mkdir .cache/rust-lock 2>/dev/null || die "another build is running; if none is, remove .cache/rust-lock"
trap 'rmdir "$root/.cache/rust-lock"' EXIT

(
    cd compare/rust-probe >/dev/null
    cargo fetch --locked
    cargo build --release --locked
)
cp .cache/rust-macos/release/rust-probe dist/macos-arm64/rust-probe

# The sources are already in .cache, so the container needs no network. It builds on its own disk: the
# compiler maps its output into memory, and that crashes on a folder shared from macOS.
image=blood-lambda-builder-rust:1.94.0
docker build -q --platform linux/arm64 -t "$image" - < scripts/rust.Dockerfile >/dev/null || die "the builder image failed to build"
docker run --rm --platform linux/arm64 --network none --name "blood-lambda-builder-rust-$$" \
    -v "$root/compare/rust-probe:/src:ro" -v "$root/.cache/cargo:/cargo" -v "$root/dist/linux-arm64:/out" \
    -e CARGO_HOME=/cargo -e CARGO_TARGET_DIR=/tmp/target -w /src \
    "$image" sh -ec "
        cargo build --release --locked --offline
        cp /tmp/target/release/rust-probe /out/rust-bootstrap
    "
