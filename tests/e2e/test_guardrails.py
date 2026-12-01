"""Pre-request guardrails end to end: real control plane, real gateway, real WASM plugins.

`scripts/e2e-core.sh` builds the example (`pii-redact`) and the `misbehave` fixture with
`gateway/plugins/build.sh --tests`; the `llm_plugin_dir` fixture copies both components into
one directory and each test starts the gateway with `LUMEWARP_LLM_MIDDLEWARE_DIR` pointing
at it. The definitions and bindings go through the REST API, exactly as an administrator
makes them: a team binding reaches every key of the team, a key binding only that key, and a
catalog-name binding the called model.

Publishing is asynchronous, so every binding is awaited by its observable effect on the
gateway (the rewritten body, the status, or the guardrail decision series) rather than by a
fixed delay. Assertions then read what actually happened: the mock upstream echoes the body
it received (redaction), or returns its normal payload (a monitor decision or a fail-open
failure); the usage row `GET /requests` returns carries the decision and the guardrail name.
"""

from __future__ import annotations

from stack import ZONE, Gateway, wait_for

EMAIL = "write to alice@example.com"
REDACTED = "write to [EMAIL]"


# --------------------------------------------------------------------------- helpers


def llm_plugins(stack) -> dict[str, dict] | None:
    """The two components as Hello reported them, or None until both are there."""
    items = stack.ok("GET", "/plugins?kind=llm-middleware")["items"]
    found = {
        item["name"]: item for item in items if item["name"] in {"pii_redact", "misbehave_test"}
    }
    if len(found) == 2 and all(
        any(gateway["connected"] and gateway["digest"] for gateway in item["gateways"])
        for item in found.values()
    ):
        return found
    return None


def start(stack, llm_plugin_dir) -> Gateway:
    gateway = stack.start_gateway(
        extra_env={"LUMEWARP_LLM_MIDDLEWARE_DIR": str(llm_plugin_dir)}
    )
    wait_for(lambda: llm_plugins(stack), 15, "llm-middleware components reported by Hello")
    return gateway


def guardrail(client, name: str, *, plugin: str = "pii_redact", params=None, **body) -> dict:
    payload = {
        "name": name,
        "plugin": plugin,
        "params": {"action": "redact"} if params is None else params,
        **body,
    }
    return client.ok("POST", "/guardrails", json=payload)


def attach(client, guardrail_id: str, **scope) -> dict:
    return client.ok("POST", f"/guardrails/{guardrail_id}/attachments", json=scope)


def chat(gateway: Gateway, key: str, model: str, content: str):
    return gateway.http.post(
        gateway.url("/v1/chat/completions"),
        json={"model": model, "messages": [{"role": "user", "content": content}]},
        headers={"authorization": f"Bearer {key}"},
    )


def request_row(stack, request_id: str) -> dict | None:
    items = stack.ok("GET", "/requests", params={"request_id": request_id})["items"]
    return items[0] if items else None


def usage_row(stack, request_id: str) -> dict:
    return wait_for(lambda: request_row(stack, request_id), 10, f"usage row {request_id}")


def decisions(gateway: Gateway) -> dict[tuple[str, str], float]:
    """`lumewarp_guardrail_decisions_total` by (guardrail, action)."""
    found: dict[tuple[str, str], float] = {}
    for line in gateway.metrics().splitlines():
        if not line.startswith("lumewarp_guardrail_decisions_total{"):
            continue
        labels = dict(
            part.split("=", 1) for part in line[line.index("{") + 1 : line.index("}")].split(",")
        )
        name = labels.get("guardrail", "").strip('"')
        action = labels.get("action", "").strip('"')
        found[(name, action)] = float(line.split()[-1])
    return found


def wait_chat(
    gateway: Gateway,
    key: str,
    model: str,
    content: str,
    *,
    what: str,
    status: int | None = None,
    echoed: str | None = None,
    decision: tuple[str, str] | None = None,
) -> None:
    """Poll the gateway until the binding under test is visibly applied.

    One request per poll: it must have `status`, the upstream must have received `echoed`
    (the echo mock returns the body), or the guardrail decision counter must have moved.
    """

    def applied() -> bool:
        response = chat(gateway, key, model, content)
        if status is not None and response.status_code != status:
            return False
        if echoed is not None:
            try:
                body = response.json()["body"]
            except ValueError:
                return False
            if body["messages"][0]["content"] != echoed:
                return False
        if decision is not None:
            return decisions(gateway).get(decision, 0) > 0
        return True

    wait_for(applied, 15, what)


def echo_model(stack, name: str) -> dict:
    """A model on a mock that echoes the request body it received back to the client."""
    port = stack.start_mock(f"echo-{name}", "--echo")
    upstream = stack.ok(
        "POST",
        "/upstreams",
        json={
            "name": f"echo-{name}",
            "kind": "openai_compatible",
            "base_url": f"http://127.0.0.1:{port}/v1",
        },
    )
    return stack.create_model(
        {
            "name": name,
            "model_type": "llm",
            "upstream_id": upstream["id"],
            "upstream_model": "echo",
        }
    )


# --------------------------------------------------------------------------- cases


def test_redact_rewrites_before_the_upstream_and_unbinding_takes_effect(
    stack, llm_plugin_dir
) -> None:
    gateway = start(stack, llm_plugin_dir)
    seeded = stack.seed()
    echo_model(stack, "guarded")

    rule = guardrail(stack, "pii-redact", params={"action": "redact"})
    attach(stack, rule["id"], zone=ZONE, team_id=seeded.team_id)
    wait_chat(
        gateway,
        seeded.a.secret,
        "guarded",
        EMAIL,
        what="the team binding to rewrite the request",
        echoed=REDACTED,
    )

    response = chat(gateway, seeded.a.secret, "guarded", EMAIL)
    assert response.status_code == 200, response.text
    received = response.json()["body"]
    assert received["messages"][0]["content"] == REDACTED, received
    record = usage_row(stack, response.headers["x-lumewarp-request-id"])
    assert (record["guardrail_action"], record["guardrail_name"]) == ("rewritten", "pii-redact")

    # Unbinding is a config change, not a restart: the same gateway process serves the
    # next version and stops rewriting.
    pid = gateway.proc.popen.pid
    attachments = stack.ok("GET", f"/guardrails/{rule['id']}/attachments")["items"]
    assert [item["team_id"] for item in attachments] == [seeded.team_id]
    removed = stack.api("DELETE", f"/guardrails/{rule['id']}/attachments/{attachments[0]['id']}")
    assert removed.status_code == 204, removed.text
    wait_chat(
        gateway,
        seeded.a.secret,
        "guarded",
        EMAIL,
        what="the binding removal to reach the gateway",
        echoed=EMAIL,
    )
    assert gateway.proc.popen.pid == pid

    plain = chat(gateway, seeded.a.secret, "guarded", EMAIL)
    assert plain.status_code == 200, plain.text
    assert plain.json()["body"]["messages"][0]["content"] == EMAIL
    record = usage_row(stack, plain.headers["x-lumewarp-request-id"])
    assert (record["guardrail_action"], record["guardrail_name"]) == (None, None)


def test_deny_stops_the_request_and_monitor_only_records(stack, llm_plugin_dir) -> None:
    gateway = start(stack, llm_plugin_dir)
    seeded = stack.seed()

    deny = guardrail(stack, "pii-deny", params={"action": "deny"})
    monitor = guardrail(stack, "pii-monitor", mode="monitor", params={"action": "deny"})
    attach(stack, deny["id"], zone=ZONE, key_id=seeded.a.id)
    attach(stack, monitor["id"], zone=ZONE, key_id=seeded.b.id)
    wait_chat(
        gateway,
        seeded.a.secret,
        "mock",
        EMAIL,
        what="the key binding to deny",
        status=400,
    )
    wait_chat(
        gateway,
        seeded.b.secret,
        "mock",
        EMAIL,
        what="the monitor binding to record monitor_denied",
        decision=("pii-monitor", "monitor_denied"),
    )

    refused = chat(gateway, seeded.a.secret, "mock", EMAIL)
    assert refused.status_code == 400, refused.text
    error = refused.json()["error"]
    assert error["code"] == "content_policy_violation"
    assert error["type"] == "invalid_request_error"
    assert error["message"] == "request contains personal data"
    record = usage_row(stack, refused.headers["x-lumewarp-request-id"])
    assert (record["guardrail_action"], record["guardrail_name"]) == ("denied", "pii-deny")
    assert (record["status"], record["error_code"], record["attempts"]) == (
        400,
        "content_policy_violation",
        0,
    ), "a denied request never reaches the upstream"

    passed = chat(gateway, seeded.b.secret, "mock", EMAIL)
    assert passed.status_code == 200, passed.text
    record = usage_row(stack, passed.headers["x-lumewarp-request-id"])
    assert (record["guardrail_action"], record["guardrail_name"]) == (
        "monitor_denied",
        "pii-monitor",
    )


def test_a_trapping_guardrail_fails_closed_or_open(stack, llm_plugin_dir) -> None:
    gateway = start(stack, llm_plugin_dir)
    seeded = stack.seed()
    upstream = stack.ok("GET", "/upstreams")["items"][0]["id"]
    closed = stack.create_model(
        {
            "name": "trap-closed",
            "model_type": "llm",
            "upstream_id": upstream,
            "upstream_model": "mock",
        }
    )
    opened = stack.create_model(
        {
            "name": "trap-open",
            "model_type": "llm",
            "upstream_id": upstream,
            "upstream_model": "mock",
        }
    )
    failing = {"mode": "trap"}
    closed_rule = guardrail(
        stack, "trap-closed", plugin="misbehave_test", params=failing, on_error="fail_closed"
    )
    open_rule = guardrail(
        stack, "trap-open", plugin="misbehave_test", params=failing, on_error="fail_open"
    )
    attach(stack, closed_rule["id"], zone=ZONE, name_id=closed["id"])
    attach(stack, open_rule["id"], zone=ZONE, name_id=opened["id"])
    wait_chat(
        gateway,
        seeded.a.secret,
        "trap-closed",
        EMAIL,
        what="the catalog-name binding to fail closed",
        status=503,
    )
    wait_chat(
        gateway,
        seeded.a.secret,
        "trap-open",
        EMAIL,
        what="the catalog-name binding to fail open",
        decision=("trap-open", "error_open"),
    )

    unavailable = chat(gateway, seeded.a.secret, "trap-closed", EMAIL)
    assert unavailable.status_code == 503, unavailable.text
    assert unavailable.json()["error"]["code"] == "guardrail_unavailable"
    record = usage_row(stack, unavailable.headers["x-lumewarp-request-id"])
    assert (record["guardrail_action"], record["guardrail_name"]) == (
        "error_closed",
        "trap-closed",
    )

    survived = chat(gateway, seeded.a.secret, "trap-open", EMAIL)
    assert survived.status_code == 200, survived.text
    record = usage_row(stack, survived.headers["x-lumewarp-request-id"])
    assert (record["guardrail_action"], record["guardrail_name"]) == ("error_open", "trap-open")


def test_a_fifth_guardrail_on_one_key_is_refused(stack, llm_plugin_dir) -> None:
    gateway = start(stack, llm_plugin_dir)
    seeded = stack.seed()
    first = guardrail(stack, "limit-0")
    attach(stack, first["id"], zone=ZONE, key_id=seeded.a.id)
    for index in range(1, 4):
        rule = guardrail(stack, f"limit-{index}")
        attach(stack, rule["id"], zone=ZONE, key_id=seeded.a.id)
    wait_chat(
        gateway,
        seeded.a.secret,
        "mock",
        "plain text",
        what="the four bindings to reach the gateway",
        decision=("limit-0", "allow"),
    )

    fifth = guardrail(stack, "limit-4")
    refused = stack.api(
        "POST",
        f"/guardrails/{fifth['id']}/attachments",
        json={"zone": ZONE, "key_id": seeded.a.id},
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "guardrail_limit"
    assert "at most 4" in refused.json()["error"]["message"]
    assert stack.ok("GET", f"/guardrails/{fifth['id']}/attachments")["items"] == []
