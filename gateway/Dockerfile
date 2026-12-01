# Build from the repository root so the workspace path dependencies and
# lumewarp-proto's `../../../proto` build input are both in the build context:
#
#   docker build -f gateway/Dockerfile -t lumewarp-gateway:0.1.0 .
#   docker build -f gateway/Dockerfile --target plugins -t lumewarp-plugins:0.1.0 .
#
# The last stage is the gateway runtime, so a build without --target still produces
# the gateway. The plugins target is independent: it compiles the examples from the
# gateway/plugins submodule and packages them for use as a Helm init container.
#
# gateway/Cargo.toml declares rust-version = "1.89", and Cargo.lock pins uuid 1.28.0,
# which needs rustc 1.89 too. The toolchain is pinned explicitly here:
# gateway/rust-toolchain.toml requests the floating "stable" channel, and it is not
# copied into the image, so rustup cannot pull another toolchain during the build.

# Each plugin crate is its own Cargo workspace and path-depends on
# lumewarp-plugin-sdk. The SDK inherits from gateway/Cargo.toml and embeds
# gateway/wit at compile time, so those files are needed; proto/ and bench/ are not.
FROM rust:1.89-slim-bookworm AS plugins-builder

ENV RUSTUP_TOOLCHAIN=1.89.0

WORKDIR /src

RUN rustup target add wasm32-wasip2

COPY gateway/Cargo.toml ./gateway/
COPY gateway/crates ./gateway/crates
COPY gateway/wit ./gateway/wit
COPY gateway/plugins ./gateway/plugins

WORKDIR /src/gateway
# Examples only: test fixtures are never shipped in the plugins image.
RUN bash plugins/build.sh

# The caller mounts an empty directory at /mnt/plugins; the default entrypoint copies
# the components into it. Helm runs this image as an init container, so all four kind
# directories must exist even if a kind had no examples.
FROM busybox:1.37.0-musl AS plugins

COPY --from=plugins-builder --chown=65532:65532 /src/gateway/target/plugins/router /plugins/router
COPY --from=plugins-builder --chown=65532:65532 /src/gateway/target/plugins/auth /plugins/auth
COPY --from=plugins-builder --chown=65532:65532 /src/gateway/target/plugins/a2a-middleware /plugins/a2a-middleware
COPY --from=plugins-builder --chown=65532:65532 /src/gateway/target/plugins/llm-middleware /plugins/llm-middleware
COPY LICENSE /licenses/LICENSE
# Owned by 65532 so a fresh Docker named volume mounted here takes this owner and the
# copy needs no root (Kubernetes emptyDirs are world-writable already).
RUN mkdir -p /mnt/plugins && chown 65532:65532 /mnt/plugins

USER 65532:65532
ENTRYPOINT ["cp", "-R", "/plugins/.", "/mnt/plugins/"]

FROM rust:1.89-slim-bookworm AS builder

ENV RUSTUP_TOOLCHAIN=1.89.0

WORKDIR /src

COPY gateway/Cargo.toml gateway/Cargo.lock ./gateway/
COPY gateway/crates ./gateway/crates
# lumewarp-plugin-host's `wasmtime::component::bindgen!` (and the SDK's
# `wit_bindgen::generate!`) resolve `../../wit` at compile time.
COPY gateway/wit ./gateway/wit
COPY proto ./proto
# lumewarp-gateway's dev-dependency `mock-upstream` lives outside the workspace; cargo
# loads its manifest while resolving the workspace even for a non-test build.
COPY bench/mock-upstream/Cargo.toml ./bench/mock-upstream/
COPY bench/mock-upstream/src ./bench/mock-upstream/src
# gateway/plugins is deliberately not copied into the gateway image: a plugin is a
# file in one of the four runtime directories (LUMEWARP_ROUTER_PLUGIN_DIR,
# LUMEWARP_AUTH_PLUGIN_DIR, LUMEWARP_A2A_MIDDLEWARE_DIR,
# LUMEWARP_LLM_MIDDLEWARE_DIR), so replacing one is a file and a restart, never an
# image build. The plugins target above builds the examples and packages them.

WORKDIR /src/gateway
RUN cargo build --release --locked -p lumewarp-gateway

# The runtime is distroless (no shell), so create the snapshot directory here and
# copy it with the nonroot owner. A plain `docker run` can then write to the
# default state directory; Kubernetes mounts an emptyDir or PVC over it.
RUN mkdir -p /out/state

FROM gcr.io/distroless/cc-debian12:nonroot AS runtime

COPY --from=builder --chown=65532:65532 /src/gateway/target/release/lumewarp /usr/local/bin/lumewarp
COPY --from=builder --chown=65532:65532 /out/state /var/lib/lumewarp
COPY LICENSE /licenses/LICENSE

USER 65532:65532
EXPOSE 4000 9464
STOPSIGNAL SIGTERM

ENTRYPOINT ["/usr/local/bin/lumewarp"]
