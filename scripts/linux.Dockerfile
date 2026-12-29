# Builds Linux arm64 executables for the provided.al2023 runtime. Amazon Linux 2023 has the same glibc
# (2.34) as that runtime, so what links here starts there.
FROM public.ecr.aws/amazonlinux/amazonlinux:2023

# The checksum is the one published in the release's SHA256SUMS.txt. Change both together.
ARG BLOOD_VERSION=0.0.26
ARG BLOOD_SHA256=5dfb7513c951b806aa32caf6c2bfedefd07e509571634624f5f27062ad219870

RUN dnf install -y -q clang20 lld20 git-core tar gzip && dnf clean all
RUN set -eu; \
    archive=/tmp/blood.tar.gz; \
    curl -fsSL -o "$archive" "https://github.com/anomalyco/blood/releases/download/v$BLOOD_VERSION/blood-$BLOOD_VERSION-linux-arm64.tar.gz"; \
    echo "$BLOOD_SHA256  $archive" | sha256sum -c -; \
    mkdir /opt/blood; \
    tar -xzf "$archive" -C /opt/blood; \
    rm "$archive"

ENV PATH=/opt/blood:$PATH BLOOD_CC=clang-20
ENV BLOOD_CACHE_DIR=/tmp/blood/cache BLOOD_DB=/tmp/blood/db BLOOD_PKG_CACHE=/tmp/blood/pkgs
WORKDIR /src
