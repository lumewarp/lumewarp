"""passthrough model type and per-request pricing

Revision ID: 0009
Revises: 0008

A model may be of type `passthrough`: vLLM root endpoints (rerank, score, pooling,
classify, tokenize, detokenize) are forwarded unchanged except for the `model` token.
It is deployed only on a `vllm` or `openai_compatible` upstream.

- `ck_models_model_type` and `ck_usage_rollup_model_type` gain `passthrough`; both are
  recreated because every constraint keeps its definition in one place.
- `models.price_nano_usd_per_request` is a per-request charge on top of token prices.
  Like the audio price it is NULL unless the model's type uses it, and it must be
  non-negative.
- Passthrough pricing is input-only, like embedding: an output price is not allowed.
  This widens `ck_models_price_both_or_neither` rather than adding a second rule.
- Passthrough forwards request bytes, so `default_body` is forbidden there too.

Every change only widens what was allowed (a new type value, a nullable column and
NULL-only settings), so existing rows satisfy the new constraints. Downgrades are not
supported (restore a database backup instead).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MODEL_TYPES = "('llm', 'embedding', 'transcription', 'decision', 'passthrough')"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_models_model_type"), "models", type_="check")
    op.create_check_constraint(
        op.f("ck_models_model_type"), "models", f"model_type IN {_MODEL_TYPES}"
    )

    # Passthrough, like embedding, prices input tokens only.
    op.drop_constraint(op.f("ck_models_price_both_or_neither"), "models", type_="check")
    op.create_check_constraint(
        op.f("ck_models_price_both_or_neither"),
        "models",
        "(model_type IN ('embedding', 'passthrough')"
        " AND (price_output_nano_usd_per_mtok IS NULL OR price_output_nano_usd_per_mtok = 0)"
        " AND (price_output_nano_usd_per_mtok IS NULL OR price_input_nano_usd_per_mtok IS NOT NULL))"
        " OR (model_type NOT IN ('embedding', 'passthrough')"
        " AND (price_input_nano_usd_per_mtok IS NULL) = (price_output_nano_usd_per_mtok IS NULL))",
    )

    op.drop_constraint(op.f("ck_models_default_body_type"), "models", type_="check")
    op.create_check_constraint(
        op.f("ck_models_default_body_type"),
        "models",
        "model_type NOT IN ('transcription', 'passthrough') OR default_body IS NULL",
    )

    op.add_column("models", sa.Column("price_nano_usd_per_request", sa.BigInteger()))
    op.create_check_constraint(
        op.f("ck_models_request_price_nonneg"),
        "models",
        "price_nano_usd_per_request IS NULL OR price_nano_usd_per_request >= 0",
    )
    op.create_check_constraint(
        op.f("ck_models_request_price_type"),
        "models",
        "model_type = 'passthrough' OR price_nano_usd_per_request IS NULL",
    )

    # usage_rollup can be large: re-adding its CHECK under the ACCESS EXCLUSIVE lock of
    # ADD CONSTRAINT would stall usage ingest for the whole scan. The widened CHECK is
    # added NOT VALID (no scan), the transaction commits, and VALIDATE then scans under
    # SHARE UPDATE EXCLUSIVE, which lets inserts continue (as in 0008). Every existing
    # row satisfies the old, narrower set, so it cannot fail.
    op.drop_constraint(op.f("ck_usage_rollup_model_type"), "usage_rollup", type_="check")
    op.execute(
        "ALTER TABLE usage_rollup ADD CONSTRAINT ck_usage_rollup_model_type"
        f" CHECK (model_type IN {_MODEL_TYPES}) NOT VALID"
    )
    with op.get_context().autocommit_block():
        op.execute("ALTER TABLE usage_rollup VALIDATE CONSTRAINT ck_usage_rollup_model_type")


def downgrade() -> None:
    """Downgrades are not supported: restore a database backup instead."""
    raise NotImplementedError("restore a database backup")
