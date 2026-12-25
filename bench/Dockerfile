# Benchmark runner image for fully dockerized Lumewarp vs LiteLLM runs.
# Build from the repository root:
#
#   docker build -f bench/Dockerfile -t lumewarp-bench/runner:dev .
#   docker build -f bench/Dockerfile --build-arg WITH_PLUGINS=1 -t lumewarp-bench/runner:dev .
#
# Contains mock-upstream, sse-bench, oha 1.16.0 (sha256-verified), Python 3,
# taskset, the Docker CLI client and bench/{scripts,litellm,lumewarp} laid out
# under /bench-repo so run.sh resolves REPO_ROOT and BENCH_DIR identically to a
# host checkout.

ARG WITH_PLUGINS=0

FROM rust:1.89-slim-bookworm AS builder

ENV RUSTUP_TOOLCHAIN=1.89.0

WORKDIR /src

COPY bench/mock-upstream/Cargo.toml bench/mock-upstream/Cargo.lock ./bench/mock-upstream/
COPY bench/mock-upstream/src ./bench/mock-upstream/src

WORKDIR /src/bench/mock-upstream
RUN cargo build --release --locked --bin mock-upstream --bin sse-bench

# Optional cheapest-first router WASM plugin build (gated behind WITH_PLUGINS=1).
FROM debian:bookworm-slim AS plugins-builder-0
RUN mkdir -p /out/plugins/router

FROM rust:1.89-slim-bookworm AS plugins-builder-1

ENV RUSTUP_TOOLCHAIN=1.89.0

WORKDIR /src

RUN rustup target add wasm32-wasip2

COPY gateway/Cargo.toml ./gateway/
COPY gateway/crates ./gateway/crates
COPY gateway/wit ./gateway/wit
COPY gateway/plugins ./gateway/plugins

WORKDIR /src/gateway
RUN bash plugins/build.sh \
    && mkdir -p /out/plugins/router \
    && cp -R /src/gateway/target/plugins/router/. /out/plugins/router/

FROM plugins-builder-${WITH_PLUGINS} AS plugins-stage

FROM docker:27-cli AS docker-cli

FROM debian:bookworm-slim AS runtime

ARG TARGETARCH

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        coreutils \
        curl \
        python3 \
        tini \
        util-linux \
    && rm -rf /var/lib/apt/lists/*

# Install oha 1.16.0 with sha256 verification.
# TARGETARCH is set by BuildKit only; the legacy builder (Ubuntu's docker.io
# without buildx) leaves it empty, so fall back to the build host's arch.
RUN set -eu; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "${arch}" in \
        amd64) \
            oha_asset="oha-linux-amd64"; \
            oha_sha256="620bb9e16fb53eabc9a3fc45f88bdb41fefa3fee5c05e75892011ce320391716"; \
            ;; \
        arm64) \
            oha_asset="oha-linux-arm64"; \
            oha_sha256="99a790eb8c3e0feaca974bd6b32f0f8d4426a0c5b289f39e833e5b2c7529cd39"; \
            ;; \
        *) \
            echo "unsupported architecture for oha: ${arch}" >&2; \
            exit 1; \
            ;; \
    esac; \
    curl -fsSL "https://github.com/hatoo/oha/releases/download/v1.16.0/${oha_asset}" -o /usr/local/bin/oha; \
    echo "${oha_sha256}  /usr/local/bin/oha" | sha256sum -c -; \
    chmod 0755 /usr/local/bin/oha

COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=builder /src/bench/mock-upstream/target/release/mock-upstream /usr/local/bin/mock-upstream
COPY --from=builder /src/bench/mock-upstream/target/release/sse-bench /usr/local/bin/sse-bench

WORKDIR /bench-repo

COPY bench/scripts ./bench/scripts
COPY bench/litellm ./bench/litellm
COPY bench/lumewarp ./bench/lumewarp
COPY --from=plugins-stage /out/plugins/router ./gateway/target/plugins/router

# Declared late so a new commit does not invalidate the tool layers above.
ARG GIT_SHA=unknown
ARG GIT_DESCRIBE=unknown
ARG GIT_DIRTY=0

ENV BENCH_IN_DOCKER=1 \
    BENCH_GIT_SHA=${GIT_SHA} \
    BENCH_GIT_DESCRIBE=${GIT_DESCRIBE} \
    BENCH_GIT_DIRTY=${GIT_DIRTY} \
    MOCK_BIN=/usr/local/bin/mock-upstream \
    SSE_BENCH_BIN=/usr/local/bin/sse-bench

LABEL org.opencontainers.image.title="lumewarp-bench-runner" \
      org.opencontainers.image.revision="${GIT_SHA}" \
      org.opencontainers.image.version="${GIT_DESCRIBE}" \
      io.lumewarp.git.dirty="${GIT_DIRTY}"

ENTRYPOINT ["/usr/bin/tini", "--", "/bench-repo/bench/scripts/run.sh"]
