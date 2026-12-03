# Quick start: standalone gateway

Standalone mode reads one YAML file and needs no control plane or database. It has no
Admin UI, self-service, shared limits or usage history; the gateway serves the catalog
in the file.

## Prerequisites

- A local OpenAI-compatible endpoint, or the bundled mock upstream.
- A Rust toolchain (the gateway declares `rust-version = "1.89"`) to build from source,
  or Docker for the published image.

## Start the mock upstream

The mock answers chat completions at `/v1/chat/completions` and reports vLLM-style
metrics. Build and run it in a separate terminal:

```sh
cargo build --release --manifest-path bench/mock-upstream/Cargo.toml
bench/mock-upstream/target/release/mock-upstream --listen 127.0.0.1:9100
```

## Configure the gateway

Save this as `/tmp/lumewarp.yaml`; it is a local demo with no client authentication.

```yaml
server:
  listen: 127.0.0.1:4000
  admin_listen: 127.0.0.1:9464
upstreams:
  - {name: local, kind: openai_compatible, base_url: 'http://127.0.0.1:9100/v1'}
models:
  - {name: mock-local, upstream: local, upstream_model: mock, type: llm}
routers:
  - {name: demo, members: [{model: mock-local}]}
```

The gateway requires an API key as soon as the YAML contains one (`server.api_keys`
or `keys`). See the [gateway reference](../operations/gateway.md) for authentication,
every YAML field, header handling, errors, metrics, tracing, and limitations.

## Run the gateway

```sh
cargo run --release --manifest-path gateway/Cargo.toml -- --config /tmp/lumewarp.yaml
```

## Make a call

In another terminal:

```sh
curl -sS -H 'Content-Type: application/json' http://127.0.0.1:4000/v1/chat/completions \
  --data-binary '{"model":"demo","messages":[{"role":"user","content":"Hello"}]}'
```

The response is the mock's OpenAI chat completion with the top-level `model` rewritten
to the name you called (trimmed here):

```json
{
  "id": "mock-001",
  "object": "chat.completion",
  "model": "demo",
  "choices": [
    {
      "index": 0,
      "message": {"role": "assistant", "content": "Hello from mock."},
      "finish_reason": "stop"
    }
  ],
  "usage": {"prompt_tokens": 8, "completion_tokens": 20, "total_tokens": 28}
}
```

Streaming works the same way:

```sh
curl -sS -N -H 'Content-Type: application/json' http://127.0.0.1:4000/v1/chat/completions \
  --data-binary '{"model":"demo","messages":[{"role":"user","content":"Hello"}],"stream":true}'
```

Each line is an SSE `data:` event, ending with `data: [DONE]`.

The admin listener is separate and unauthenticated:

```sh
curl -sS http://127.0.0.1:9464/metrics
curl -sS http://127.0.0.1:9464/readyz
```

`/readyz` answers `ready` once a config is loaded; `/healthz` answers `ok` on the same
listener.

## Run the published image

The same YAML works in the release image. Inside a container the listeners must bind
`0.0.0.0`, so change the two `server` addresses to `0.0.0.0:4000` and
`0.0.0.0:9464` before mounting it:

```sh
docker run --rm -p 4000:4000 -p 127.0.0.1:9464:9464 \
  -v /tmp/lumewarp.yaml:/etc/lumewarp/lumewarp.yaml:ro \
  ghcr.io/lumewarp/lumewarp-gateway:<version> \
  --config /etc/lumewarp/lumewarp.yaml
```

The image runs as user 65532; `/var/lib/lumewarp` is writable for the cached snapshot
when the gateway runs in control-plane mode. Published tags are listed in
[Deploy](../operations/index.md#images-and-chart).

## Next

- Add keys, teams and limits to the YAML: [Gateway YAML](../reference/gateway-yaml.md).
- Use an Anthropic client: [Anthropic Messages](../using/anthropic-messages.md).
- Let a control plane own the configuration instead: [Quick start: with the control
  plane](./quickstart-control-plane.md).
