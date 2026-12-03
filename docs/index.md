---
layout: home
hero:
  name: Lumewarp
  text: A fast, manageable LLM gateway
  tagline: A Rust data plane for OpenAI-compatible upstreams and Anthropic Messages clients, with a control plane for teams, keys, guardrails, budgets and routing.
  image:
    src: /logo.svg
    alt: Lumewarp
  actions:
    - theme: brand
      text: Get started
      link: /guide/
    - theme: alt
      text: Call the gateway
      link: /using/
    - theme: alt
      text: API reference
      link: /reference/control-plane-api
features:
  - title: You call models with a key
    details: OpenAI, Responses and Anthropic Messages endpoints, MCP and A2A proxying, guardrails, errors and limits, as a client sees them.
    link: /using/
  - title: You manage a team or an org
    details: Members, keys, limits and budgets, models and routers, guardrails, usage, requests and audit.
    link: /admin/
  - title: You run Lumewarp
    details: Install, settings, sign-in, metrics and alerts, upgrades and troubleshooting.
    link: /operations/
  - title: You extend it
    details: Router strategies, upstream auth, A2A middleware and LLM guardrails as WASM plugins; sign-in and authorization as Python plugins.
    link: /extending/
---
