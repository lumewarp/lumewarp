"""Gateway config warnings (P0-4): what a stream mirrors on its session row.

`Hello.warnings`/`Hello.visible_env` arrive once per stream and every `Ack.warnings`
replaces the previous version's warnings; gateway data is untrusted, so excess entries and
malformed env names are dropped without ending the stream.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import select

from lumewarp_control_plane._proto.lumewarp.config.v1 import config_service_pb2 as cpb
from lumewarp_control_plane.db import SessionFactory
from lumewarp_control_plane.grpc import registry_for
from lumewarp_control_plane.models import GatewaySession
from tests.grpc.test_config_service import _open_stream, _publish, _seed, _start

MISSING = "credential_missing"


async def _session(factory: SessionFactory, scope: str, gateway_id: str) -> GatewaySession:
    async with factory() as session:
        row = await session.get(GatewaySession, (scope, gateway_id))
        assert row is not None
        return row


async def _wait_for(factory: SessionFactory, scope: str, gateway_id: str, predicate):
    async with asyncio.timeout(3):
        while True:
            row = await _session(factory, scope, gateway_id)
            if predicate(row):
                return row
            await asyncio.sleep(0.01)


async def _rows(factory: SessionFactory, scope: str) -> list[GatewaySession]:
    async with factory() as session:
        return list(
            (
                await session.scalars(
                    select(GatewaySession)
                    .where(GatewaySession.zone == scope)
                    .order_by(GatewaySession.gateway_id)
                )
            ).all()
        )


@pytest.mark.asyncio
async def test_hello_warnings_and_visible_env_are_stored(session_factory: SessionFactory):
    scope, tokens = await _seed(session_factory)
    server, channel, stub = await _start(session_factory, scope)
    try:
        call = await _open_stream(
            stub,
            tokens["gateway-a"],
            "gateway-a",
            warnings=(
                cpb.ConfigWarning(
                    kind=MISSING,
                    name="upstream:vllm-a",
                    reason="LUMEWARP_VLLM_KEY is not set",
                ),
                cpb.ConfigWarning(kind=MISSING, name="mcp:search", reason="secret_ref missing"),
            ),
            visible_env=(
                "PATH",
                "OPENAI_API_KEY",
                "not a name",
                "1BAD",
                "X" * 201,
                "PATH",
            ),
        )
        assert (await call.read()).WhichOneof("update") == "full"
        row = await _session(session_factory, scope, call.gateway_id)
        assert row.connected is True
        assert row.config_warnings == [
            {
                "kind": MISSING,
                "name": "upstream:vllm-a",
                "reason": "LUMEWARP_VLLM_KEY is not set",
            },
            {"kind": MISSING, "name": "mcp:search", "reason": "secret_ref missing"},
        ]
        # Names only: invalid, over-long and repeated names are dropped, the rest kept.
        assert row.visible_env == ["PATH", "OPENAI_API_KEY"]
    finally:
        await channel.close()
        await server.stop(0)


@pytest.mark.asyncio
async def test_ack_replaces_config_warnings_and_visible_env(
    session_factory: SessionFactory,
):
    scope, tokens = await _seed(session_factory, versions=(1,))
    server, channel, stub = await _start(session_factory, scope)
    call = await _open_stream(
        stub,
        tokens["gateway-a"],
        "gateway-a",
        warnings=(
            cpb.ConfigWarning(kind=MISSING, name="upstream:old", reason="from the disk snapshot"),
        ),
        visible_env=("PATH",),
        capabilities=("config_warnings",),
    )
    try:
        assert (await call.read()).WhichOneof("update") == "full"
        assert (await _session(session_factory, scope, call.gateway_id)).config_warnings[0][
            "name"
        ] == "upstream:old"

        await call.write(
            cpb.GatewayMessage(
                ack=cpb.Ack(
                    version=1,
                    warnings=[
                        cpb.ConfigWarning(kind=MISSING, name="a2a:search", reason="token unset")
                    ],
                    visible_env=["PATH", "HOME"],
                )
            )
        )
        row = await _wait_for(
            session_factory, scope, call.gateway_id, lambda r: r.acked_version == 1
        )
        assert row.config_warnings == [
            {"kind": MISSING, "name": "a2a:search", "reason": "token unset"}
        ]
        assert sorted(row.visible_env) == ["HOME", "PATH"]

        await _publish(session_factory, scope, 2)
        registry_for(server).notify_published(scope, 2)
        update = await asyncio.wait_for(call.read(), 2)
        assert update.WhichOneof("update") == "delta"
        # An empty Ack.warnings clears the previous version's warnings.
        await call.write(cpb.GatewayMessage(ack=cpb.Ack(version=2)))
        row = await _wait_for(
            session_factory, scope, call.gateway_id, lambda r: r.acked_version == 2
        )
        # The Ack names the variables the newly served version references.
        assert row.config_warnings == []
        assert row.visible_env == []
    finally:
        call.cancel()
        await channel.close()
        await server.stop(0)


@pytest.mark.asyncio
async def test_oversize_warning_and_env_lists_are_capped(session_factory: SessionFactory):
    scope, tokens = await _seed(session_factory)
    server, channel, stub = await _start(session_factory, scope)
    warnings = tuple(
        cpb.ConfigWarning(kind=MISSING, name=f"upstream:u{i}", reason="x" * 1000)
        for i in range(300)
    ) + (
        # Kind is a fixed lower-snake class: unknown shapes are dropped.
        cpb.ConfigWarning(kind="Not-A-Class", name="upstream:ignored", reason=""),
        cpb.ConfigWarning(kind=MISSING, name="upstream:" + "n" * 400, reason=""),
        cpb.ConfigWarning(kind=MISSING, name="", reason=""),
    )
    env: list[str] = [f"V{i}" for i in range(300)]
    env += ["not a name", "1BAD", "X" * 201, "V0"]
    try:
        call = await _open_stream(
            stub,
            tokens["gateway-a"],
            "gateway-a",
            warnings=warnings,
            visible_env=tuple(env),
        )
        # The stream stays usable: the excess is dropped, not a NACK.
        assert (await call.read()).WhichOneof("update") == "full"
        row = await _session(session_factory, scope, call.gateway_id)
        assert len(row.config_warnings) == 200
        assert {warning["name"] for warning in row.config_warnings} == {
            f"upstream:u{i}" for i in range(200)
        }
        assert all(len(warning["reason"]) == 500 for warning in row.config_warnings)
        assert len(row.visible_env) == 100
        assert row.visible_env == [f"V{i}" for i in range(100)]

        # A long name is kept up to the cap.
        long_name = "upstream:" + "n" * 400
        await call.write(
            cpb.GatewayMessage(
                ack=cpb.Ack(
                    version=1,
                    warnings=[cpb.ConfigWarning(kind=MISSING, name=long_name, reason="")],
                )
            )
        )
        row = await _wait_for(
            session_factory, scope, call.gateway_id, lambda r: r.acked_version == 1
        )
        assert row.config_warnings == [{"kind": MISSING, "name": long_name[:256], "reason": ""}]
        # The stored JSON stays trivially serializable for the API.
        assert json.loads(json.dumps(row.config_warnings)) == row.config_warnings
    finally:
        call.cancel()
        await channel.close()
        await server.stop(0)


@pytest.mark.asyncio
async def test_hello_without_warnings_stores_empty_lists(session_factory: SessionFactory):
    scope, tokens = await _seed(session_factory)
    server, channel, stub = await _start(session_factory, scope)
    try:
        call = await _open_stream(stub, tokens["gateway-a"], "gateway-a")
        assert (await call.read()).WhichOneof("update") == "full"
        rows = await _rows(session_factory, scope)
        assert len(rows) == 1
        assert rows[0].config_warnings == []
        assert rows[0].visible_env == []
    finally:
        await channel.close()
        await server.stop(0)
