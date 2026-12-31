"""`GET /upstreams/{id}/models` asks a gateway of the upstream's zone for `/models`."""

from __future__ import annotations

import json

import httpx
import pytest

from lumewarp_control_plane import upstream_client
from lumewarp_control_plane._proto.lumewarp.config.v1 import config_service_pb2 as cpb
from lumewarp_control_plane.grpc import ProbeUnavailable
from lumewarp_control_plane.models import Zone
from tests.api.helpers import (
    ADMIN_AUTH,
    FakeRegistry,
    app_zone,
    report_plugins,
    suffix,
    use_registry,
)

PLUGIN = "hmac_signature"
AUTH_SCHEMA = {
    "type": "object",
    "properties": {"ttl_ms": {"type": "integer", "minimum": 1}},
    "required": ["ttl_ms"],
    "additionalProperties": False,
}
AUTH = {"plugin": PLUGIN, "params": {"ttl_ms": 1000}, "timeout_ms": 2500}
KEY = "sk-fetch-models-secret-9a1b"


def _no_direct(monkeypatch) -> None:
    """Fail the test if the control plane calls the upstream itself."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"direct upstream call: {request.url}")

    monkeypatch.setattr(upstream_client, "transport", httpx.MockTransport(handler))


def _upstream(client, **body) -> dict:
    body = {"name": f"up-{suffix()}", "kind": "vllm", "base_url": "http://vllm.test/v1", **body}
    response = client.post("/api/v1/upstreams", json=body, headers=ADMIN_AUTH)
    assert response.status_code == 201, response.text
    return response.json()


def _ok(body: bytes, status: int = 200) -> cpb.ProbeResult:
    return cpb.ProbeResult(request_id="r", ok=True, status=status, latency_ms=3, models_body=body)


def test_lists_models_from_the_gateways_raw_body(client, api_scope, monkeypatch) -> None:
    _no_direct(monkeypatch)
    payload = {
        "object": "list",
        "data": [
            {"id": "qwen3", "object": "model", "max_model_len": 32768},
            {"id": "gpt-4o", "object": "model"},
            {"id": "qwen3", "max_model_len": 1},
            {"id": "", "max_model_len": 5},
            {"id": "bool", "max_model_len": True},
            {
                "id": "router/llama",
                "context_length": 131072,
                "top_provider": {"max_completion_tokens": 8192},
            },
            {"id": "groq", "context_window": 8192, "max_completion_tokens": 4096},
            "garbage",
        ],
    }
    up = _upstream(client, api_key=KEY)
    registry = FakeRegistry(_ok(json.dumps(payload).encode()))
    use_registry(client, registry)
    response = client.get(f"/api/v1/upstreams/{up['id']}/models", headers=ADMIN_AUTH)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "models": [
            {"id": "bool", "max_input_tokens": None, "max_output_tokens": None},
            {"id": "gpt-4o", "max_input_tokens": None, "max_output_tokens": None},
            {"id": "groq", "max_input_tokens": 8192, "max_output_tokens": 4096},
            # vLLM reports no output limit: the context window bounds it.
            {"id": "qwen3", "max_input_tokens": 32768, "max_output_tokens": 32768},
            {"id": "router/llama", "max_input_tokens": 131072, "max_output_tokens": 8192},
        ]
    }
    assert registry.calls == [(api_scope, up["name"], "", None, True, 17.0)]
    assert KEY not in response.text


async def test_the_gateway_resolves_any_credential_kind(client, api_scope, monkeypatch) -> None:
    _no_direct(monkeypatch)
    registry = FakeRegistry(_ok(b'{"data": []}'))
    use_registry(client, registry)
    names = []
    for extra in ({}, {"api_key": KEY}, {"api_key_ref": "LW_TEST_FETCH_KEY"}):
        up = _upstream(client, **extra)
        names.append(up["name"])
        response = client.get(f"/api/v1/upstreams/{up['id']}/models", headers=ADMIN_AUTH)
        assert response.status_code == 200, response.text
        assert response.json() == {"models": []}
    assert registry.calls == [(api_scope, name, "", None, True, 17.0) for name in names]
    assert KEY not in response.text


async def test_a_plugin_upstream_lists_models_through_the_gateway(client, committed, api_scope):
    await report_plugins(
        committed,
        api_scope,
        f"gw-{suffix()}",
        {("upstream-auth", PLUGIN): (AUTH_SCHEMA, None)},
        connected=True,
    )
    up = _upstream(client, auth=AUTH)
    registry = FakeRegistry(_ok(b'{"data": [{"id": "actual"}]}'))
    use_registry(client, registry)
    response = client.get(f"/api/v1/upstreams/{up['id']}/models", headers=ADMIN_AUTH)
    assert response.status_code == 200, response.text
    assert [m["id"] for m in response.json()["models"]] == ["actual"]
    assert registry.calls == [(api_scope, up["name"], "", PLUGIN, True, 17.0)]


async def test_models_fetch_asks_the_upstreams_zone(client, committed) -> None:
    zone = f"other-{suffix()}"
    committed.add(Zone(id=zone, name=zone))
    await committed.commit()
    up = _upstream(client, zone=zone)
    registry = FakeRegistry(_ok(b'{"data": []}'))
    use_registry(client, registry)
    response = client.get(f"/api/v1/upstreams/{up['id']}/models", headers=ADMIN_AUTH)
    assert response.status_code == 200, response.text
    assert registry.calls[0][0] == zone


def test_no_gateway_connected_is_409(client) -> None:
    up = _upstream(client)
    assert client.app.state.runtime.grpc_server is None
    response = client.get(f"/api/v1/upstreams/{up['id']}/models", headers=ADMIN_AUTH)
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "no_gateway_for_probe"
    assert app_zone(client) in error["message"]


def test_a_gateway_without_upstream_models_is_409(client) -> None:
    up = _upstream(client)
    use_registry(
        client,
        FakeRegistry(
            error=ProbeUnavailable(
                f"a connected gateway of zone {app_zone(client)!r} answers probes but is too"
                " old to list models: it does not advertise upstream_models"
            )
        ),
    )
    response = client.get(f"/api/v1/upstreams/{up['id']}/models", headers=ADMIN_AUTH)
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "no_gateway_for_probe"
    assert "too old" in error["message"] and "upstream_models" in error["message"]


@pytest.mark.parametrize(
    ("result", "needle"),
    [
        (cpb.ProbeResult(request_id="r", ok=False, latency_ms=2, error_class="connect"), "connect"),
        (cpb.ProbeResult(request_id="r", ok=False, latency_ms=2, error_class="timeout"), "timeout"),
        (
            cpb.ProbeResult(
                request_id="r", ok=False, status=401, latency_ms=2, error_class="upstream_status"
            ),
            "HTTP 401",
        ),
        (
            cpb.ProbeResult(request_id="r", ok=False, latency_ms=2, error_class="protocol"),
            "protocol",
        ),
    ],
)
def test_failed_probes_are_502_with_url_and_status_or_class(client, result, needle) -> None:
    up = _upstream(client, api_key=KEY)
    use_registry(client, FakeRegistry(result))
    response = client.get(f"/api/v1/upstreams/{up['id']}/models", headers=ADMIN_AUTH)
    assert response.status_code == 502, response.text
    error = response.json()["error"]
    assert error["code"] == "upstream_unavailable"
    assert "http://vllm.test/v1/models" in error["message"]
    assert needle in error["message"]
    assert KEY not in response.text


@pytest.mark.parametrize("error_class", ["not_found", "not_found_model", "config"])
def test_snapshot_classes_are_502_explaining_the_gateway(client, error_class) -> None:
    up = _upstream(client)
    use_registry(
        client,
        FakeRegistry(
            cpb.ProbeResult(request_id="r", ok=False, latency_ms=1, error_class=error_class)
        ),
    )
    response = client.get(f"/api/v1/upstreams/{up['id']}/models", headers=ADMIN_AUTH)
    assert response.status_code == 502, response.text
    error = response.json()["error"]
    assert error["code"] == "upstream_unavailable"
    message = error["message"]
    assert "http://vllm.test/v1/models" in message
    assert "has not applied this upstream's saved configuration" in message
    assert "cannot use its credential" in message
    assert error_class in message


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b'{"data": {"id": "x"}}',
        b"[1]",
        b"",
        b'{"data": [{"id": "secret-body-marker-3f1a"}]} trailing',
    ],
)
def test_malformed_bodies_are_502_without_echoing_them(client, body) -> None:
    up = _upstream(client)
    use_registry(client, FakeRegistry(_ok(body)))
    response = client.get(f"/api/v1/upstreams/{up['id']}/models", headers=ADMIN_AUTH)
    assert response.status_code == 502, response.text
    error = response.json()["error"]
    assert error["code"] == "upstream_unavailable"
    assert "http://vllm.test/v1/models" in error["message"]
    assert "OpenAI model list" in error["message"]
    assert "secret-body-marker-3f1a" not in response.text


def test_unknown_upstream_is_404(client) -> None:
    response = client.get(
        "/api/v1/upstreams/00000000-0000-7000-8000-000000000000/models", headers=ADMIN_AUTH
    )
    assert response.status_code == 404
