---
title: Control plane API
outline: false
aside: false
---

<script setup>
import { withBase } from "vitepress";
</script>

# Control plane API

The management API, generated from the control plane's code. A running control plane
serves the same document at `/openapi.json` and an interactive copy at `/docs`.

- **Base URL**: the control plane's HTTP listener (`LUMEWARP_HTTP_BIND`, default `http://127.0.0.1:8091`, with API routes under `/api/v1`).
- **Authentication**: browser session cookie (from OIDC or break-glass sign-in, plus `X-Lumewarp-CSRF` on writes) or a personal access token (`Authorization: Bearer lwp-…`). Alertmanager webhooks (`POST /api/v1/alerts/alertmanager`) use `Authorization: Bearer <LUMEWARP_ALERTMANAGER_TOKEN>`.
- **Errors**: `{"error": {"code": "…", "message": "…"}}`; full table in [Error codes](./errors.md#control-plane).

Download: <a :href="withBase('/openapi/control-plane.json')" target="_blank" download>control-plane.json</a>

<ClientOnly>
  <SwaggerUi spec="/openapi/control-plane.json" />
</ClientOnly>
