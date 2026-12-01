"""Migration 0009 widens the model type checks and adds per-request pricing."""

import json
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from lumewarp_control_plane import migrate
from tests.conftest import create_database, drop_database

_CATALOG_INSERT = text("INSERT INTO catalog_names (id, name, kind) VALUES (:id, :name, 'model')")
_MODEL_INSERT = text(
    "INSERT INTO models ("
    " name_id, kind, model_type, price_input_nano_usd_per_mtok,"
    " price_output_nano_usd_per_mtok, price_nano_usd_per_request, default_body"
    ") VALUES ("
    " :id, 'model', :model_type, :input_price, :output_price, :request_price,"
    " CAST(:default_body AS jsonb)"
    ")"
)
_ROLLUP_INSERT = text(
    "INSERT INTO usage_rollup ("
    " bucket_start, dims_hash, zone, team_id, key_id, owner_kind, owner_id, kind,"
    " endpoint, model_type, requested, model, status_class, outcome, fallback, latency_hist"
    ") VALUES ("
    " '2026-03-10T10:00:00+00', :hash, 'default', :team_id, :key_id, 'user', :owner_id,"
    " 'llm', :endpoint, :model_type, 'm', 'm', '2xx', 'completed', false, '{}'::bigint[]"
    ")"
)


async def _model(
    conn: AsyncConnection,
    model_type: str,
    *,
    input_price: int | None = None,
    output_price: int | None = None,
    request_price: int | None = None,
    default_body: dict | None = None,
) -> uuid.UUID:
    name_id = uuid.uuid4()
    await conn.execute(_CATALOG_INSERT, {"id": name_id, "name": f"model-{name_id.hex[:12]}"})
    await conn.execute(
        _MODEL_INSERT,
        {
            "id": name_id,
            "model_type": model_type,
            "input_price": input_price,
            "output_price": output_price,
            "request_price": request_price,
            "default_body": None if default_body is None else json.dumps(default_body),
        },
    )
    return name_id


async def _rollup(conn: AsyncConnection, model_type: str) -> None:
    await conn.execute(
        _ROLLUP_INSERT,
        {
            "hash": uuid.uuid4().bytes + uuid.uuid4().bytes,
            "team_id": uuid.uuid4(),
            "key_id": uuid.uuid4(),
            "owner_id": uuid.uuid4(),
            "endpoint": "vllm_rerank",
            "model_type": model_type,
        },
    )


async def test_upgrade_from_0008_keeps_rows_and_enforces_passthrough_checks() -> None:
    url = await create_database()
    engine = create_async_engine(url)
    try:
        await migrate.upgrade(engine, "0008")
        legacy = uuid.uuid4()
        async with engine.begin() as conn:
            await conn.execute(_CATALOG_INSERT, {"id": legacy, "name": "legacy"})
            await conn.execute(
                text("INSERT INTO models (name_id, kind, model_type) VALUES (:id, 'model', 'llm')"),
                {"id": legacy},
            )
            await _rollup(conn, "llm")

        await migrate.upgrade(engine, "head")

        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT model_type, price_nano_usd_per_request FROM models"
                        " WHERE name_id = :id"
                    ),
                    {"id": legacy},
                )
            ).one()
            assert row.model_type == "llm"
            assert row.price_nano_usd_per_request is None
            assert await conn.scalar(text("SELECT model_type FROM usage_rollup")) == "llm"

        async with engine.begin() as conn:
            await _model(
                conn,
                "passthrough",
                input_price=7,
                request_price=42,
            )
            await _rollup(conn, "passthrough")

        # Existing rows survive, and the widened checks accept the new value.
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM models")) == 2
            assert await conn.scalar(text("SELECT count(*) FROM usage_rollup")) == 2

        for kwargs, model_type in (
            ({"request_price": 1}, "llm"),
            ({"output_price": 1}, "passthrough"),
            ({"default_body": {"top_k": 1}}, "passthrough"),
            ({"request_price": -1}, "passthrough"),
            ({}, "bogus"),
        ):
            with pytest.raises(IntegrityError):
                async with engine.begin() as conn:
                    await _model(conn, model_type, **kwargs)

        with pytest.raises(IntegrityError):
            async with engine.begin() as conn:
                await _rollup(conn, "bogus")
    finally:
        await engine.dispose()
        await drop_database(url)
