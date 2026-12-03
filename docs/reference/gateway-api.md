---
title: Gateway API
outline: false
aside: false
---

<script setup>
import { withBase } from "vitepress";
</script>

# Gateway API

The API clients call, generated from the gateway's own endpoint and error tables
(`lumewarp openapi` prints it). Request and response bodies of the OpenAI-compatible
endpoints pass through, so this document lists only the fields the gateway itself reads;
every other field is the upstream's.

- **Base URL**: the gateway's primary listener (`server.listen`, default port 4000 on all interfaces, `0.0.0.0:4000`, behind your TLS terminator in production). Health and metrics live on the separate admin listener (`server.admin_listen`, default `127.0.0.1:9464`).
- **Authentication**: `Authorization: Bearer <key>` on `/v1/*` and `/vllm/*` (also `x-api-key` on `/v1/messages`); `X-Lumewarp-Key: <key>` on `/mcp*` and `/a2a*`. See [Authentication and keys](../using/index.md).
- **Errors**: OpenAI-shaped JSON on every endpoint except `/v1/messages` (Anthropic-shaped); full table in [Error codes](./errors.md#gateway).

Download: <a :href="withBase('/openapi/gateway.json')" target="_blank" download>gateway.json</a>

<ClientOnly>
  <SwaggerUi spec="/openapi/gateway.json" />
</ClientOnly>
