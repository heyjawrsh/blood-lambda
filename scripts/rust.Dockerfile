# Builds compare/rust-probe for the provided.al2023 runtime, on the same base image as linux.Dockerfile.
FROM public.ecr.aws/amazonlinux/amazonlinux:2023

# The checksum is the one published beside this version of rustup-init. Change both together. RUST_VERSION
# is the one in compare/rust-probe/rust-toolchain.toml.
ARG RUSTUP_VERSION=1.28.2
ARG RUSTUP_SHA256=e3853c5a252fca15252d07cb23a1bdd9377a8c6f3efa01531109281ae47f841c
ARG RUST_VERSION=1.94.0

RUN dnf install -y -q gcc && dnf clean all
ENV RUSTUP_HOME=/opt/rustup PATH=/opt/cargo/bin:$PATH
RUN set -eu; \
    curl -fsSL -o /tmp/rustup-init "https://static.rust-lang.org/rustup/archive/$RUSTUP_VERSION/aarch64-unknown-linux-gnu/rustup-init"; \
    echo "$RUSTUP_SHA256  /tmp/rustup-init" | sha256sum -c -; \
    chmod +x /tmp/rustup-init; \
    CARGO_HOME=/opt/cargo /tmp/rustup-init -y -q --no-modify-path --profile minimal --default-toolchain "$RUST_VERSION"; \
    rm /tmp/rustup-init
