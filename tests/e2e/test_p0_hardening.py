"""P0 hardening through real processes: a missing upstream credential degrades only that
upstream (ACK, never a zone-wide NACK), a stalled upstream stream is cut by the idle
timeout, and spooled usage events survive a gateway restart while the control plane is down.
Runs under scripts/e2e-core.sh.
"""

import time

import httpx
from stack import wait_for

MISSING_ENV = "LUMEWARP_E2E_NO_SUCH_UPSTREAM_KEY"


def _model(stack, name: str, upstream_id: str) -> dict:
    return stack.create_model(
        {
            "name": name,
            "upstream_id": upstream_id,
            "upstream_model": "mock",
            "model_type": "llm",
        }
    )


def _upstream(stack, name: str, port: int, **extra) -> dict:
    return stack.ok(
        "POST",
        "/upstreams",
        json={
            "name": name,
            "kind": "openai_compatible",
            "base_url": f"http://127.0.0.1:{port}/v1",
            **extra,
        },
    )


def test_missing_credential_degrades_only_that_upstream(stack):
    seeded = stack.seed()
    broken = _upstream(stack, "broken", stack.mock_port, api_key_ref=MISSING_ENV)
    _model(stack, "broken-a", broken["id"])
    gw = stack.start_gateway()

    # The gateway ACKs the version that carries the degraded upstream (no NACK).
    def degraded() -> bool:
        return gw.chat(seeded.a.secret, model="broken-a").status_code != 404

    wait_for(degraded, 20, "gateway serves the degraded model's name")
    response = gw.chat(seeded.a.secret, model="broken-a")
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "upstream_credential_missing", response.text
    assert gw.chat(seeded.a.secret).status_code == 200  # the healthy router still works

    version = stack.current_version()
    wait_for(
        lambda: (gw.status() or {}).get("acked_version") == version,
        10,
        "gateway ACKed the current version",
    )
    status = gw.status()
    assert not status.get("last_nack_version"), status

    upstreams = stack.ok("GET", "/upstreams")["items"]
    row = next(u for u in upstreams if u["name"] == "broken")
    wait_for(
        lambda: next(
            u for u in stack.ok("GET", "/upstreams")["items"] if u["name"] == "broken"
        )["credential_missing_gateways"],
        10,
        "credential_missing_gateways reported",
    )
    healthy = next(u for u in upstreams if u["name"] == "mock")
    assert healthy["credential_missing_gateways"] == []
    assert row["id"] == broken["id"]

    # The zone is not stuck on a NACKed version: a revocation takes effect at once.
    assert gw.chat(seeded.b.secret).status_code == 200
    stack.ok("POST", f"/keys/{seeded.b.id}/revoke")
    wait_for(
        lambda: gw.chat(seeded.b.secret).status_code == 401, 2, "revoked key rejected within 2 s"
    )
    assert gw.chat(seeded.a.secret, model="broken-a").status_code == 503
    assert gw.chat(seeded.a.secret).status_code == 200


def test_stalled_stream_is_cut_by_the_idle_timeout(stack):
    seeded = stack.seed()
    port = stack.start_mock(
        "mock-stall",
        "--headers-first",
        "--stream-chunks",
        "5",
        "--chunk-interval-ms",
        "8000",
    )
    up = _upstream(stack, "stall", port)
    _model(stack, "stall-a", up["id"])
    gw = stack.start_gateway(extra_env={"LUMEWARP_STREAM_IDLE_TIMEOUT_MS": "800"})
    wait_for(
        lambda: gw.chat(seeded.a.secret, model="stall-a").status_code != 404,
        20,
        "stalling model served",
    )

    started = time.monotonic()
    request_id = None
    body = {"model": "stall-a", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
    try:
        with httpx.stream(
            "POST",
            gw.url("/v1/chat/completions"),
            json=body,
            headers={"authorization": f"Bearer {seeded.a.secret}"},
            timeout=20,
        ) as response:
            assert response.status_code == 200
            request_id = response.headers["x-lumewarp-request-id"]
            for _ in response.iter_bytes():
                pass
    except httpx.HTTPError:
        pass  # an aborted chunked body is how the client sees the cut
    elapsed = time.monotonic() - started
    assert elapsed < 6, f"stream held {elapsed:.1f}s despite an 800 ms idle timeout"
    assert request_id

    def row():
        return next((r for r in stack.usage_rows() if str(r["request_id"]) == request_id), None)

    wait_for(row, 10, "usage row of the cut stream")
    assert row()["error_code"] == "stream_idle_timeout", dict(row())


def test_usage_spool_survives_gateway_restart_while_control_plane_is_down(stack):
    seeded = stack.seed()
    state = stack.dir / "spool-state"
    gw = stack.start_gateway(state_dir=state, tag="spool-one")
    first = gw.chat(seeded.a.secret)
    assert first.status_code == 200
    ids = [first.headers["x-lumewarp-request-id"]]

    stack.stop_cp()
    for _ in range(12):
        response = gw.chat(seeded.a.secret)
        assert response.status_code == 200, response.text
        ids.append(response.headers["x-lumewarp-request-id"])
    time.sleep(0.5)  # the writer's 100 ms fsync interval
    gw.stop()
    assert any((state / "usage-spool").iterdir()), "nothing was spooled"

    stack.start_cp()
    gw = stack.start_gateway(state_dir=state, tag="spool-three")
    wait_for(
        lambda: set(ids) <= {str(r["request_id"]) for r in stack.usage_rows()},
        30,
        "spooled usage events arrived after the restart",
    )
    time.sleep(1.5)  # a replay would show up as extra rows
    rows = [str(r["request_id"]) for r in stack.usage_rows()]
    for request_id in ids:
        assert rows.count(request_id) == 1, request_id
    assert len(rows) == len(set(rows))
