"""Pydantic request/response schemas for the admin API.

Inputs reject unknown fields. Outputs are built from ORM rows (`from_attributes=True`) and
never contain hashes or raw secrets.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from datetime import date as date_type
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

from lumewarp_control_plane.api import field_docs
from lumewarp_control_plane.compiler.validate import (
    BUILTIN_AUTH,
    DEFAULT_BODY_RESERVED_KEYS,
    body_object_problem,
    card_url_problem,
    health_url_problem,
    metrics_url_problem,
    reasoning_problem,
    target_url_problem,
    upstream_url_problem,
)
from lumewarp_control_plane.models import (
    CatalogKind,
    GuardrailMode,
    GuardrailOnError,
    InheritedFrom,
    InstallationRole,
    KeyLifecycle,
    KeyMinCreatorRole,
    KeyOwnerKind,
    McpDefinitionKind,
    McpDefinitionState,
    McpReviewMode,
    ModelAccess,
    ModelType,
    PluginKind,
    RequestOutcome,
    StickyBy,
    StreamUsageMode,
    TeamRole,
    TrafficKind,
    UpstreamKind,
    UsageState,
)

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_MODEL_NAME = re.compile(r"[^\s\x00-\x1f\x7f]+")


def _not_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value


def _model_name(value: str) -> str:
    """Strip, then require a non-empty alias without whitespace or control characters."""
    name = value.strip()
    if not _MODEL_NAME.fullmatch(name):
        raise ValueError(
            "model names must be non-empty and contain no whitespace or control characters"
        )
    return name


def _env_name(value: str | None) -> str | None:
    if value is None:
        return None
    if not _ENV_NAME.fullmatch(value):
        raise ValueError("api_key_ref must be an environment variable name")
    return value


def _future(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is not None and value <= datetime.now(UTC):
        raise ValueError("expires_at must be in the future")
    return value


Name = Annotated[str, Field(min_length=1, max_length=200), AfterValidator(_not_blank)]
ModelName = Annotated[str, Field(min_length=1, max_length=400), AfterValidator(_model_name)]


class ApiModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid", protected_namespaces=(), json_schema_extra=field_docs.describe
    )


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorBody(BaseModel):
    """The `{error: {code, message}}` shape every non-2xx response uses."""

    error: ErrorDetail


class ReadModel(BaseModel):
    model_config = ConfigDict(from_attributes=True, protected_namespaces=())


class Page[T](ReadModel):
    items: list[T]
    next_cursor: str | None = None


# --------------------------------------------------------------------------- policy


# `^[a-z][a-z0-9_-]{0,62}$`: MCP server and A2A agent names (snapshot.proto, L4).
_TARGET_NAME = re.compile(r"[a-z][a-z0-9_-]{0,62}")


def _target_name(value: str) -> str:
    """A server or agent name: the gateway's own rule, so a grant always resolves."""
    if not _TARGET_NAME.fullmatch(value):
        raise ValueError("must match ^[a-z][a-z0-9_-]{0,62}$")
    if "__" in value:
        raise ValueError("must not contain '__' (the tool name separator)")
    return value


def _tool_name(value: str) -> str:
    """An upstream tool name, exactly as reported: no control characters, 1..=256 bytes."""
    if not value or value != value.strip():
        raise ValueError("tool names must be non-empty and contain no surrounding whitespace")
    if any(char < " " or char == "\x7f" for char in value):
        raise ValueError("tool names must contain no control characters")
    if len(value.encode("utf-8")) > 256:
        raise ValueError("tool names are at most 256 bytes")
    return value


class McpGrantIn(ApiModel):
    """One MCP server grant: every approved tool, or exactly `tools`."""

    server: Annotated[str, AfterValidator(_target_name)]
    all_tools: bool = False
    # Ignored when all_tools; upstream tool names, without the `<server>__` prefix.
    tools: list[Annotated[str, AfterValidator(_tool_name)]] = Field(default_factory=list)


class McpGrantOut(ReadModel):
    server: str
    all_tools: bool
    tools: list[str]


class PolicyFields(ApiModel):
    """Writable policy columns shared by teams, team members and service accounts.

    `model_access`/`allowed_models`, `mcp_access`/`mcp_servers` and
    `a2a_access`/`a2a_agents` cannot be null. On update, omitted fields keep their current
    value. MCP and A2A access mirror model access: `inherit` keeps the parent's set, `all`
    grants everything the parent allows, `list` grants exactly these rows (empty = deny
    all). Limits and budgets are per zone and written through `PUT /zones/{zone}/limits`.
    """

    model_access: ModelAccess | None = None
    allowed_models: list[str] | None = None
    allowed_groups: list[Name] | None = None
    mcp_access: ModelAccess | None = None
    mcp_servers: list[McpGrantIn] | None = None
    a2a_access: ModelAccess | None = None
    a2a_agents: list[Annotated[str, AfterValidator(_target_name)]] | None = None

    @field_validator("allowed_models")
    @classmethod
    def _clean_models(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned: list[str] = []
        for item in value:
            name = _model_name(item)
            if name not in cleaned:
                cleaned.append(name)
        return cleaned

    @field_validator("allowed_groups")
    @classmethod
    def _clean_groups(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else list(dict.fromkeys(value))

    @field_validator("mcp_servers")
    @classmethod
    def _merge_servers(cls, value: list[McpGrantIn] | None) -> list[McpGrantIn] | None:
        """A repeated server merges (`all_tools` ORs, tools union), as the gateway reads it."""
        if value is None:
            return None
        merged: dict[str, McpGrantIn] = {}
        for grant in value:
            current = merged.get(grant.server)
            if current is None:
                merged[grant.server] = grant
                continue
            current.all_tools = current.all_tools or grant.all_tools
            if not current.all_tools:
                current.tools = list(dict.fromkeys([*current.tools, *grant.tools]))
        return list(merged.values())

    @field_validator("a2a_agents")
    @classmethod
    def _clean_agents(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else list(dict.fromkeys(value))

    @model_validator(mode="after")
    def _non_nullable_fields(self) -> PolicyFields:
        for name in ("model_access", "mcp_access", "a2a_access"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        for name in ("allowed_models", "allowed_groups", "mcp_servers", "a2a_agents"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null; send [] to deny all")
        return self


class PolicyOut(ReadModel):
    model_access: ModelAccess
    allowed_models: list[str] = Field(description="The level's own directly granted names.")
    allowed_groups: list[str] = Field(description="The level's own granted model groups.")
    granted_models: list[str] = Field(
        description="`allowed_models` plus the current members of `allowed_groups`: the"
        " level's own set under `list`, before the parent narrows it."
    )
    mcp_access: ModelAccess
    mcp_servers: list[McpGrantOut]
    a2a_access: ModelAccess
    a2a_agents: list[str]
    # The default zone's values, kept for convenience; the authoritative view is
    # `limits_by_zone`.
    rpm_limit: int | None = None
    tpm_limit: int | None = None
    budget_nano_usd: int | None = None
    limits_by_zone: dict[str, ZoneLimitsOut] = Field(
        default_factory=dict,
        description="This level's own limits and budget in every zone that sets one.",
    )


class TeamKeyLimits(ApiModel):
    """Self-service limits for user-owned (member) keys. NULL = unlimited.

    They are source-only: the API enforces the count on create and the lifetime on
    create, rotate and expiry updates. They never enter a snapshot. Service-account keys
    are not member keys and are exempt.
    """

    max_keys_per_member: int | None = Field(default=None, gt=0)
    max_member_key_lifetime_seconds: int | None = Field(default=None, gt=0)


class TeamMemberDefaults(ApiModel):
    """Per-member default limits: an exception overrides them, the team clamps them.

    Source-only like `TeamKeyLimits`; they compile into each member's effective policy
    rather than into a separate level. A team admin may set them; `TEAM_QUOTA_SET` is only
    needed for the team's own totals and model list.
    """

    member_rpm_default: int | None = Field(default=None, gt=0)
    member_tpm_default: int | None = Field(default=None, gt=0)


class ZoneLimitsOut(ReadModel):
    """One level's own limits and budget in one zone. Both absent limits = none."""

    rpm_limit: int | None = None
    tpm_limit: int | None = None
    budget_nano_usd: int | None = None


class ZoneMemberDefaultsOut(ReadModel):
    """A team's per-zone default limits for its members."""

    rpm_limit: int | None = None
    tpm_limit: int | None = None


class ZoneLimitSet(ApiModel):
    """`PUT /zones/{zone}/limits`: the owner and its limits in that zone.

    Exactly one owner shape: `org_id` alone, `team_id` alone, `team_id` + `user_id`, or
    `team_id` + `service_account_id`. Every limit is optional; null (or omitting every
    limit) means no limit at this level in the zone.
    """

    org_id: uuid.UUID | None = None
    team_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None
    service_account_id: uuid.UUID | None = None
    rpm_limit: int | None = Field(default=None, gt=0)
    tpm_limit: int | None = Field(default=None, gt=0)
    max_parallel: int | None = Field(
        default=None, deprecated=True, description="Ignored; accepted for compatibility."
    )
    budget_nano_usd: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _one_owner(self) -> ZoneLimitSet:
        if self.org_id is not None:
            if self.team_id is not None or self.user_id is not None:
                raise ValueError("org_id cannot be combined with a team or user")
            if self.service_account_id is not None:
                raise ValueError("org_id cannot be combined with a service account")
            return self
        if self.team_id is None:
            raise ValueError("provide org_id, team_id, or team_id with user_id/service_account_id")
        if self.user_id is not None and self.service_account_id is not None:
            raise ValueError("user_id and service_account_id are mutually exclusive")
        return self


class ZoneMemberDefaultsSet(ApiModel):
    """`PUT /zones/{zone}/member-defaults`: a team's default limits for its members.

    Null means "no default"; omitting every value deletes the row.
    """

    team_id: uuid.UUID
    rpm_limit: int | None = Field(default=None, gt=0)
    tpm_limit: int | None = Field(default=None, gt=0)
    max_parallel: int | None = Field(
        default=None, deprecated=True, description="Ignored; accepted for compatibility."
    )


class OrgCreate(PolicyFields):
    name: Name


class OrgUpdate(PolicyFields):
    name: Name | None = None


_EFFECTIVE_MODELS = (
    "The callable names this level allows after inheritance (groups expanded, intersected"
    " down from the org); null = every name in the catalog."
)


class OrgOut(PolicyOut):
    id: uuid.UUID
    name: str
    created_at: datetime
    updated_at: datetime
    effective_models: list[str] | None = Field(default=None, description=_EFFECTIVE_MODELS)
    # Present for an installation admin reading an archived org; the list endpoint only
    # returns live orgs.
    deleted_at: datetime | None = None


class OrgAdminOut(ReadModel):
    """An org admin: a local `org_admins` row, or an installation admin listed by inheritance.

    `inherited_from` is `installation` for an installation admin (who administers every
    org). Without a local row (`direct` false) it is read-only here, and `assigned_by`/
    `assigned_at` are those of the installation role.
    """

    org_id: uuid.UUID
    user_id: uuid.UUID
    email: str
    display_name: str
    is_active: bool
    assigned_by: uuid.UUID | None
    assigned_at: datetime
    inherited_from: InheritedFrom | None = None
    # False when the user has no local `org_admins` row: nothing to remove here.
    direct: bool = True


class OrgTeamUsageOut(ApiModel):
    """One team's usage inside an org, aggregated from the hourly usage rollup at query time."""

    zone: str | None = Field(default=None, description="The zone filter, null = all zones.")
    team_id: uuid.UUID
    team_name: str
    archived: bool
    requests: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_nano_usd: int
    unknown_cost_count: int


class OrgUsageOut(ApiModel):
    zone: str | None = Field(default=None, description="The zone filter, null = all zones.")
    org_id: uuid.UUID
    org_name: str
    teams: list[OrgTeamUsageOut]
    requests: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_nano_usd: int
    unknown_cost_count: int


class TeamCreate(PolicyFields, TeamKeyLimits):
    name: Name
    org_id: uuid.UUID


class TeamUpdate(PolicyFields, TeamKeyLimits):
    name: Name | None = None


class TeamBasicOut(ReadModel, TeamKeyLimits):
    """What any member of a team may read: no team policy.

    A member's effective policy (team narrowed by their own) comes from `/users/me`; a
    member must not see the team's own allowlist, limits or budget. `org_id` is here so a
    client can tell whether the team belongs to an org the caller administers.
    """

    id: uuid.UUID
    org_id: uuid.UUID
    name: str
    created_at: datetime
    updated_at: datetime


class TeamOut(PolicyOut, TeamBasicOut, TeamMemberDefaults):
    """The whole team, including its policy: team admins and installation admins only."""

    effective_models: list[str] | None = Field(default=None, description=_EFFECTIVE_MODELS)
    member_defaults_by_zone: dict[str, ZoneMemberDefaultsOut] = Field(
        default_factory=dict,
        description="This team's member-default limits in every zone that sets one.",
    )


class MemberUpsert(PolicyFields):
    role: TeamRole


class MemberCreate(MemberUpsert):
    user_id: uuid.UUID | None = None
    email: str | None = Field(default=None, min_length=1, max_length=320)

    @model_validator(mode="after")
    def _one_user(self) -> MemberCreate:
        if (self.user_id is None) == (self.email is None):
            raise ValueError("provide exactly one of user_id or email")
        if self.email is not None and not self.email.strip():
            raise ValueError("email must not be blank")
        return self


class MemberUpdate(PolicyFields):
    role: TeamRole | None = None


class MemberOut(PolicyOut):
    """A direct member, or an admin of the team by inheritance (`inherited_from`).

    An inherited-only row has role `admin`, no membership to edit or remove (it changes at
    the org or installation level), and its timestamps are those of the inherited role.
    A direct member who also inherits the role keeps their direct row with `inherited_from`
    set; removing the membership then leaves their keys in place.
    """

    team_id: uuid.UUID
    user_id: uuid.UUID
    email: str
    display_name: str
    user_active: bool
    role: TeamRole
    member_scope_id: uuid.UUID
    created_at: datetime
    updated_at: datetime
    inherited_from: InheritedFrom | None = None
    # False for an inherited-only row: there is no membership to edit or remove.
    direct: bool = True


class ServiceAccountCreate(PolicyFields):
    name: Name
    description: str = Field(default="", max_length=2000)


class ServiceAccountUpdate(PolicyFields):
    name: Name | None = None
    description: str | None = Field(default=None, max_length=2000)
    # False deactivates the account (its keys leave the snapshot); True reactivates it.
    is_active: bool | None = None


class ServiceAccountOut(PolicyOut):
    id: uuid.UUID
    team_id: uuid.UUID
    name: str
    description: str
    is_active: bool
    created_by_user_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


# A key narrows its owner or inherits it; it never widens to `all`.
KeyModelAccess = Literal[ModelAccess.INHERIT, ModelAccess.LIST]


def _clean_model_list(cls, value: list[str] | None) -> list[str] | None:
    if value is None:
        return None
    return list(dict.fromkeys(_model_name(item) for item in value))


def _clean_group_list(cls, value: list[str] | None) -> list[str] | None:
    return None if value is None else list(dict.fromkeys(value))


def _key_models_not_null[T: BaseModel](body: T) -> T:
    for name in ("model_access", "allowed_models", "allowed_groups"):
        if name in body.model_fields_set and getattr(body, name) is None:
            raise ValueError(f"{name} cannot be null")
    return body


class KeyCreate(ApiModel):
    name: Name
    expires_at: datetime | None = None
    # The zone whose snapshots this key is compiled into and whose key rules apply.
    # Omitted = the default zone; immutable after creation.
    zone: ZoneId | None = None
    # Omit to create a key owned by the caller.
    service_account_id: uuid.UUID | None = None
    # The key level of the hierarchy: no value here means no extra limiter scope. The
    # effective value is capped at the owner's (422 above it); this is enforced by keys.py.
    rpm_limit: int | None = Field(default=None, gt=0)
    tpm_limit: int | None = Field(default=None, gt=0)
    max_parallel: int | None = Field(
        default=None, deprecated=True, description="Ignored; accepted for compatibility."
    )
    model_access: KeyModelAccess | None = None
    allowed_models: list[str] | None = None
    allowed_groups: list[Name] | None = None

    _clean_models = field_validator("allowed_models")(_clean_model_list)
    _clean_groups = field_validator("allowed_groups")(_clean_group_list)

    @field_validator("expires_at")
    @classmethod
    def _aware_expiry(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("expires_at must include a timezone")
        return _future(value)

    @model_validator(mode="after")
    def _non_nullable(self) -> KeyCreate:
        return _key_models_not_null(self)


class KeyUpdate(ApiModel):
    """PATCH: omitted fields are unchanged; an explicit null clears a key limit."""

    name: Name | None = None
    expires_at: datetime | None = None
    lifecycle: KeyLifecycle | None = None
    rpm_limit: int | None = Field(default=None, gt=0)
    tpm_limit: int | None = Field(default=None, gt=0)
    max_parallel: int | None = Field(
        default=None, deprecated=True, description="Ignored; accepted for compatibility."
    )
    model_access: KeyModelAccess | None = None
    allowed_models: list[str] | None = None
    allowed_groups: list[Name] | None = None

    _clean_models = field_validator("allowed_models")(_clean_model_list)
    _clean_groups = field_validator("allowed_groups")(_clean_group_list)

    @field_validator("expires_at")
    @classmethod
    def _aware_expiry(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("expires_at must include a timezone")
        return value

    @model_validator(mode="after")
    def _non_nullable(self) -> KeyUpdate:
        return _key_models_not_null(self)


MAX_ROTATION_GRACE_SECONDS = 24 * 3600


class KeyRotate(ApiModel):
    """Optional body of `rotateKey`. Grace 0 replaces the secret immediately."""

    grace_seconds: int = Field(default=0, ge=0, le=MAX_ROTATION_GRACE_SECONDS)


class KeyRefOut(ReadModel):
    """One key named the same way wherever the API shows it.

    The team and org names come from the key's own rows, so they are only ever returned
    alongside a key the caller may already see. `org_id` and `org_name` are nullable
    because the org is an outer join, not because a live team can lack one.
    """

    id: uuid.UUID = Field(description="The key's public id, the same as `key_id`.")
    name: str = Field(description="The key's current name.")
    display_prefix: str = Field(
        description="The start of the secret (`lw-...`); never the secret itself."
    )
    team_id: uuid.UUID = Field(description="The team the key belongs to.")
    team_name: str = Field(description="That team's name.")
    org_id: uuid.UUID | None = Field(description="The team's org id, when it resolves.")
    org_name: str | None = Field(description="The team's org name, when it resolves.")
    owner_kind: KeyOwnerKind = Field(description="`user` or `service_account`.")
    user_id: uuid.UUID | None = Field(
        description="The owning user; null for a service account's key."
    )
    service_account_id: uuid.UUID | None = Field(
        description="The owning service account; null for a user's key."
    )
    service_account_name: str | None = Field(
        description="That service account's name; null for a user's key."
    )
    lifecycle: KeyLifecycle = Field(description="`active`, `suspended` or `revoked`.")


class KeyOut(ReadModel):
    id: uuid.UUID
    team_id: uuid.UUID
    zone: str
    # Rules of the key's zone (or its team) that this existing key no longer satisfies.
    # Such a key keeps working until it expires or is rotated.
    rule_violations: list[str] = Field(default_factory=list)
    rpm_limit: int | None
    tpm_limit: int | None
    owner_kind: KeyOwnerKind
    user_id: uuid.UUID | None
    service_account_id: uuid.UUID | None
    name: str
    display_prefix: str
    lifecycle: KeyLifecycle
    suspended_reason: str | None
    expires_at: datetime | None
    # End of the rotation grace period for the previous secret; NULL when there is none.
    # The previous hash itself is never exposed.
    previous_key_expires_at: datetime | None
    revoked_at: datetime | None
    created_by_user_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    model_access: ModelAccess = Field(
        description="`inherit` (the owner's models) or `list` (narrowed to the grants below)."
    )
    allowed_models: list[str] = Field(description="The key's own directly granted names.")
    allowed_groups: list[str] = Field(description="The key's own granted model groups.")
    granted_models: list[str] = Field(
        description="`allowed_models` plus the members of `allowed_groups`, before the"
        " owner's set narrows them."
    )


class KeyCreated(ApiModel):
    key: KeyOut
    secret: str


# --------------------------------------------------------------------------- routing


INT32_MAX = 2**31 - 1
# RFC 9110 token: what the gateway accepts as a header name (hyper HeaderName).
_HEADER_TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
# Split names are metric labels on the gateway (snapshot.rs::validate_split).
_SPLIT_NAME = re.compile(r"[A-Za-z0-9_.-]{1,32}")
MAX_SPLITS = 16
MAX_RETRY_ATTEMPTS = 5


def _base_url(value: str | None) -> str | None:
    if value is None:
        return None
    if problem := upstream_url_problem(value):
        raise ValueError(f"base_url {problem}")
    return value.rstrip("/")


def _metrics_url(value: str | None) -> str | None:
    """Gateway rule (router.rs::metrics_uri): explicit URL is plain http(s), no userinfo."""
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if problem := metrics_url_problem(value):
        raise ValueError(f"metrics_url {problem}")
    return value


class HealthCheckIn(ApiModel):
    """Active probe: GET <url> every interval; 2xx within timeout = success."""

    interval_ms: int = Field(ge=1000, le=INT32_MAX)
    timeout_ms: int = Field(ge=1, le=INT32_MAX, description="Must be below interval_ms.")
    unhealthy_threshold: int | None = Field(
        default=None, ge=1, le=1000, description="Consecutive failures; null = 3."
    )
    healthy_threshold: int | None = Field(
        default=None, ge=1, le=1000, description="Consecutive successes; null = 1."
    )

    @model_validator(mode="after")
    def _timeout_below_interval(self) -> HealthCheckIn:
        if self.timeout_ms >= self.interval_ms:
            raise ValueError("timeout_ms must be below interval_ms")
        return self


class HealthCheckOut(ReadModel):
    interval_ms: int
    timeout_ms: int
    unhealthy_threshold: int | None
    healthy_threshold: int | None


class CircuitBreakerIn(ApiModel):
    failure_threshold: int | None = Field(
        default=None, ge=1, le=1000, description="Consecutive failures to open; null = 5."
    )
    open_ms: int | None = Field(
        default=None, ge=1, le=INT32_MAX, description="Open time before a trial; null = 30000."
    )


class CircuitBreakerOut(ReadModel):
    failure_threshold: int | None
    open_ms: int | None


def _force_field() -> Any:
    # default_factory: an OpenAPI `default` would make it required in the generated UI client.
    return Field(
        default_factory=lambda: False,
        description="Save although connected gateways lack the plugin; they will NACK.",
    )


_API_KEY_DOC = (
    "Bearer token, stored sealed with LUMEWARP_ENCRYPTION_KEY and never returned. "
    "Mutually exclusive with api_key_ref."
)


def _api_key(value: SecretStr | None) -> SecretStr | None:
    if value is None:
        return None
    raw = value.get_secret_value()
    # It becomes an HTTP header value on every gateway: visible ASCII only.
    if not all("!" <= c <= "~" for c in raw):
        raise ValueError("api_key must be printable ASCII without spaces")
    return value


def _health_url(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    value = value.strip()
    if problem := health_url_problem(value):
        raise ValueError(f"health_url {problem}")
    return value


class UpstreamAuthIn(ApiModel):
    """Outbound credentials from a WASM `upstream-auth` plugin (proto `UpstreamAuth`).

    Only a WASM plugin is valid on an LLM upstream: a static bearer is `api_key_ref` or
    `api_key`, and the MCP/A2A built-ins (`none`, `static_bearer`, `passthrough`) are
    refused. The plugin reads its own secrets from the gateway environment, so this shape
    carries settings only.
    """

    plugin: AuthPluginName
    params: Params = Field(default_factory=dict)
    # WASM plugin only: how long one call may run; 0 = the gateway default (60 s).
    timeout_ms: int = Field(default=0, ge=0, le=INT32_MAX)

    @field_validator("plugin")
    @classmethod
    def _wasm_plugin(cls, value: str) -> str:
        if value in BUILTIN_AUTH:
            raise ValueError(
                "must be a WASM upstream-auth plugin; on an LLM upstream a static bearer is"
                " api_key or api_key_ref"
            )
        return value


class UpstreamCreate(ApiModel):
    health_url: str | None = Field(default=None, max_length=2000)

    _check_health_url = field_validator("health_url")(_health_url)
    zone: ZoneId | None = Field(
        default=None,
        description=(
            "Config zone the upstream belongs to, set on create and never changed; null ="
            " the default zone."
        ),
    )
    name: Name
    kind: UpstreamKind
    base_url: str = Field(min_length=1)
    api_key_ref: str | None = Field(default=None, max_length=200)
    api_key: SecretStr | None = Field(
        default=None, min_length=1, max_length=4096, description=_API_KEY_DOC
    )
    auth: UpstreamAuthIn | None = None
    timeout_ms: int = Field(default=0, ge=0)
    stream_usage_mode: StreamUsageMode = StreamUsageMode.INCLUDE_USAGE
    health_check: HealthCheckIn | None = None
    circuit_breaker: CircuitBreakerIn | None = None
    metrics_url: str | None = Field(default=None, max_length=2000)
    force: bool = _force_field()

    @field_validator("base_url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        return _base_url(value)  # type: ignore[return-value]

    @field_validator("api_key_ref")
    @classmethod
    def _check_api_key_ref(cls, value: str | None) -> str | None:
        return _env_name(value)

    @field_validator("api_key")
    @classmethod
    def _check_api_key(cls, value: SecretStr | None) -> SecretStr | None:
        return _api_key(value)

    @field_validator("metrics_url")
    @classmethod
    def _check_metrics_url(cls, value: str | None) -> str | None:
        return _metrics_url(value)

    @model_validator(mode="after")
    def _one_credential(self) -> UpstreamCreate:
        if self.api_key is not None and self.api_key_ref is not None:
            raise ValueError("set api_key or api_key_ref, not both")
        if self.auth is not None and (self.api_key is not None or self.api_key_ref is not None):
            raise ValueError("set auth or an API key, not both")
        return self


class UpstreamUpdate(ApiModel):
    """PATCH: omitted fields are unchanged; `health_check`, `circuit_breaker` and
    `metrics_url` accept null to remove the setting. `api_key` replaces the stored key
    (and clears `api_key_ref`); null removes it. Setting `api_key_ref` removes a stored key.
    """

    health_url: str | None = Field(default=None, max_length=2000)

    _check_health_url = field_validator("health_url")(_health_url)

    name: Name | None = None
    kind: UpstreamKind | None = None
    base_url: str | None = Field(default=None, min_length=1)
    api_key_ref: str | None = Field(default=None, max_length=200)
    api_key: SecretStr | None = Field(
        default=None, min_length=1, max_length=4096, description=_API_KEY_DOC
    )
    auth: UpstreamAuthIn | None = None
    timeout_ms: int | None = Field(default=None, ge=0)
    stream_usage_mode: StreamUsageMode | None = None
    health_check: HealthCheckIn | None = None
    circuit_breaker: CircuitBreakerIn | None = None
    metrics_url: str | None = Field(default=None, max_length=2000)
    force: bool = _force_field()

    @field_validator("base_url")
    @classmethod
    def _http_url(cls, value: str | None) -> str | None:
        return _base_url(value)

    @field_validator("api_key_ref")
    @classmethod
    def _check_api_key_ref(cls, value: str | None) -> str | None:
        return _env_name(value)

    @field_validator("api_key")
    @classmethod
    def _check_api_key(cls, value: SecretStr | None) -> SecretStr | None:
        return _api_key(value)

    @field_validator("metrics_url")
    @classmethod
    def _check_metrics_url(cls, value: str | None) -> str | None:
        return _metrics_url(value)

    @model_validator(mode="after")
    def _one_credential(self) -> UpstreamUpdate:
        if self.api_key is not None and self.api_key_ref is not None:
            raise ValueError("set api_key or api_key_ref, not both")
        if self.auth is not None and (self.api_key is not None or self.api_key_ref is not None):
            raise ValueError("set auth or an API key, not both")
        return self


class ProbeResultOut(ReadModel):
    """The last control-plane Test now of the saved settings (not a gateway check)."""

    at: datetime
    ok: bool
    ok_at: datetime | None = Field(description="The last successful one, if any.")


def _probe(row: Any) -> ProbeResultOut | None:
    if row.probe_at is None or row.probe_ok is None:
        return None
    return ProbeResultOut(at=row.probe_at, ok=row.probe_ok, ok_at=row.probe_ok_at)


class PluginRefOut(ReadModel):
    plugin: str
    params: dict[str, Any]
    timeout_ms: int = Field(
        description="One plugin call's timeout in ms; 0 = the gateway's 60 s default."
    )


class UpstreamOut(ReadModel):
    health_url: str | None
    id: uuid.UUID
    zone: str
    name: str
    kind: UpstreamKind
    base_url: str
    api_key_ref: str | None
    api_key_set: bool = Field(
        description="A sealed api_key is stored (its value is never returned)."
    )
    auth: PluginRefOut | None = Field(
        default=None, description="The WASM upstream-auth plugin; null = none."
    )
    timeout_ms: int
    stream_usage_mode: StreamUsageMode
    health_check: HealthCheckOut | None
    circuit_breaker: CircuitBreakerOut | None
    metrics_url: str | None
    health: Literal["healthy", "unhealthy", "unknown", "not_probed"] = Field(
        default="not_probed",
        description=(
            "Active health check as connected gateways report it: unhealthy if any says so,"
            " unknown when no connected gateway has reported it yet."
        ),
    )
    credential_missing_gateways: list[str] = Field(
        default_factory=list,
        description=(
            "Connected gateways in its zone that report a missing credential for this"
            " upstream; empty when none."
        ),
    )
    credential_env_visible: bool | None = Field(
        default=None,
        description=(
            "Whether a connected gateway in its zone lists `api_key_ref` in"
            " `Hello.visible_env`; null when it has no `api_key_ref`, no gateway in the"
            " zone is connected, or none of them advertises `config_warnings` (an older gateway"
            " does not report it)."
        ),
    )
    probe: ProbeResultOut | None = Field(
        default=None,
        description="The last Test now of the saved settings from the control plane, if any.",
    )
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="before")
    @classmethod
    def _from_row(cls, data: Any) -> Any:
        if isinstance(data, dict) or not hasattr(data, "health_check_interval_ms"):
            return data
        health = None
        if data.health_check_interval_ms is not None:
            health = HealthCheckOut(
                interval_ms=data.health_check_interval_ms,
                timeout_ms=data.health_check_timeout_ms,
                unhealthy_threshold=data.health_check_unhealthy_threshold,
                healthy_threshold=data.health_check_healthy_threshold,
            )
        breaker = None
        if data.circuit_breaker_enabled:
            breaker = CircuitBreakerOut(
                failure_threshold=data.circuit_failure_threshold, open_ms=data.circuit_open_ms
            )
        return {
            "id": data.id,
            "zone": data.zone,
            "name": data.name,
            "kind": data.kind,
            "base_url": data.base_url,
            "api_key_ref": data.api_key_ref,
            "api_key_set": data.api_key_ciphertext is not None,
            "auth": (
                PluginRefOut(
                    plugin=data.auth_plugin,
                    params=data.auth_params or {},
                    timeout_ms=data.auth_timeout_ms,
                )
                if data.auth_plugin is not None
                else None
            ),
            "timeout_ms": data.timeout_ms,
            "stream_usage_mode": data.stream_usage_mode,
            "health_url": data.health_url,
            "health_check": health,
            "circuit_breaker": breaker,
            "metrics_url": data.metrics_url,
            "probe": _probe(data),
            "created_at": data.created_at,
            "updated_at": data.updated_at,
        }


def _body_object(value: dict[str, Any] | None, what: str) -> dict[str, Any] | None:
    if value is None:
        return None
    if problem := body_object_problem(value, what, DEFAULT_BODY_RESERVED_KEYS):
        raise ValueError(problem)
    return value


class ReasoningIn(ApiModel):
    """How the OpenAI `reasoning_effort` field is handled for this model."""

    mode: Literal["passthrough", "strip", "mapped"] = Field(
        default="passthrough",
        description=(
            "passthrough: forward it; strip: remove it; mapped: replace it with the"
            " JSON object mapped to its level (e.g. chat_template_kwargs for vLLM)."
        ),
    )
    fragments: dict[str, dict[str, Any]] | None = Field(
        default=None,
        description=(
            "mapped only: 1–16 levels mapped to request objects. Level names match"
            " ^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$."
        ),
    )
    default_level: str | None = Field(
        default=None, description="Used when the client sends no reasoning_effort."
    )

    @model_validator(mode="after")
    def _shape(self) -> ReasoningIn:
        fragments = self.fragments or None
        if fragments is not None:
            for level, fragment in fragments.items():
                if problem := body_object_problem(fragment, f"fragment {level!r}"):
                    raise ValueError(problem)
        if problem := reasoning_problem(self.mode, fragments, self.default_level):
            raise ValueError(problem)
        self.fragments = fragments if self.mode == "mapped" else None
        return self


class ReasoningOut(ReadModel):
    mode: Literal["passthrough", "strip", "mapped"]
    fragments: dict[str, dict[str, Any]] | None
    default_level: str | None


class ChatCheckIn(ApiModel):
    interval_ms: int = Field(ge=1000, le=INT32_MAX)
    timeout_ms: int = Field(ge=1, le=INT32_MAX)
    unhealthy_threshold: int | None = Field(
        default=None, ge=1, le=1000, description="Consecutive failures; null = 3."
    )
    healthy_threshold: int | None = Field(
        default=None, ge=1, le=1000, description="Consecutive successes; null = 1."
    )

    @model_validator(mode="after")
    def _timeout_below_interval(self) -> ChatCheckIn:
        if self.timeout_ms >= self.interval_ms:
            raise ValueError("timeout_ms must be below interval_ms")
        return self


class ChatCheckOut(ReadModel):
    interval_ms: int
    timeout_ms: int
    unhealthy_threshold: int | None
    healthy_threshold: int | None


HealthState = Literal["healthy", "unhealthy", "unknown", "not_probed"]


class _ModelSettings(ApiModel):
    max_input_tokens: int | None = Field(
        default=None, ge=1, le=INT32_MAX, description="Context window; informational."
    )
    max_output_tokens: int | None = Field(
        default=None,
        ge=1,
        le=INT32_MAX,
        description="Requests asking for more max_tokens / max_completion_tokens get a 400.",
    )
    default_body: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Merged under each request body: the client's fields win, objects on both"
            " sides merge. Must not set model, stream or stream_options."
        ),
    )
    reasoning: ReasoningIn | None = Field(default=None, description="null = passthrough.")
    chat_check: ChatCheckIn | None = Field(
        default=None,
        description=(
            "Periodic type-specific probe sent by every gateway through this model;"
            " while it fails the model gets no traffic. null = not probed (Test now still"
            " works). Probes may incur upstream charges."
        ),
    )

    @field_validator("default_body")
    @classmethod
    def _check_default_body(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return _body_object(value, "default_body") or None


class ModelCreate(_ModelSettings):
    """A model definition: a callable name and its type-wide settings. It is served only
    where it has a deployment (`PUT /models/{id}/deployments/{zone}`).
    """

    model_type: ModelType
    price_nano_usd_per_audio_second: int | None = Field(default=None, ge=0)
    name: ModelName
    price_input_nano_usd_per_mtok: int | None = Field(default=None, ge=0)
    price_nano_usd_per_request: int | None = Field(default=None, ge=0)
    price_output_nano_usd_per_mtok: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _price_pair(self) -> ModelCreate:
        validate_model_settings(self)
        return self


def validate_model_settings(value: Any) -> None:
    """Validate the complete desired state, including merged PATCH values.

    Unknown pricing is all NULL. Transcription allows a token pair, audio pricing,
    both, or neither; embedding and passthrough allow input alone (or an explicit zero
    output), and passthrough may add a per-request price.
    """
    kind = value.model_type
    pi = value.price_input_nano_usd_per_mtok
    po = value.price_output_nano_usd_per_mtok
    if kind in ("embedding", "passthrough"):
        if po not in (None, 0) or (pi is None and po is not None):
            raise ValueError(f"{kind} pricing needs input and output must be null or zero")
    elif (pi is None) != (po is None):
        raise ValueError("price input and output must both be set or both be null")
    if kind != "transcription" and value.price_nano_usd_per_audio_second is not None:
        raise ValueError("audio price is only allowed on transcription models")
    if kind != "passthrough" and value.price_nano_usd_per_request is not None:
        raise ValueError("per-request price is only allowed on passthrough models")
    if kind in ("transcription", "passthrough") and value.default_body is not None:
        raise ValueError(f"default_body is not allowed on {kind} models")
    reasoning = getattr(value, "reasoning", None)
    mode = reasoning.mode if reasoning else getattr(value, "reasoning_mode", "passthrough")
    fragments = reasoning.fragments if reasoning else getattr(value, "reasoning_fragments", None)
    level = (
        reasoning.default_level if reasoning else getattr(value, "reasoning_default_level", None)
    )
    if kind != "llm" and (
        value.max_output_tokens is not None or mode != "passthrough" or fragments or level
    ):
        raise ValueError("reasoning and max_output_tokens are only allowed on llm models")


class ModelUpdate(_ModelSettings):
    """PATCH: omitted fields are unchanged; the limits, default_body and reasoning accept
    null to remove the setting.
    """

    model_type: ModelType | None = None
    price_nano_usd_per_audio_second: int | None = Field(default=None, ge=0)
    name: ModelName | None = None
    price_input_nano_usd_per_mtok: int | None = Field(default=None, ge=0)
    price_nano_usd_per_request: int | None = Field(default=None, ge=0)
    price_output_nano_usd_per_mtok: int | None = Field(default=None, ge=0)
    keep_old_name_as_alias: bool = Field(
        default=False,
        description="With a new name: add an alias under the old name, with its grants.",
    )


class ModelDeploymentOut(ReadModel):
    """One zone that serves a model, through one upstream model."""

    zone: str
    upstream_id: uuid.UUID
    upstream_name: str
    upstream_model: str
    chat_check: ChatCheckOut | None = Field(
        default=None,
        description=(
            "Periodic type-specific probe sent through this deployment; null = not probed."
        ),
    )
    health: HealthState = Field(
        default="not_probed",
        description=(
            "Chat check as this zone's connected gateways report it: unhealthy if any says"
            " so, unknown when none has reported it yet."
        ),
    )
    probe: ProbeResultOut | None = Field(
        default=None,
        description="The last Test now of this deployment from the control plane, if any.",
    )
    created_at: datetime
    updated_at: datetime


class ModelDeploymentIn(ApiModel):
    """The deployment to create or replace in one zone."""

    upstream_id: uuid.UUID = Field(description="An upstream of the deployment's zone.")
    upstream_model: str = Field(min_length=1, max_length=400)
    chat_check: ChatCheckIn | None = Field(
        default=None,
        description=(
            "Periodic type-specific probe sent by every gateway through this deployment;"
            " while it fails the model gets no traffic there. null = not probed (Test now"
            " still works). Probes may incur upstream charges."
        ),
    )


class ModelOut(ReadModel):
    model_type: ModelType
    price_nano_usd_per_audio_second: int | None
    id: uuid.UUID
    name: str
    price_input_nano_usd_per_mtok: int | None
    price_nano_usd_per_request: int | None
    price_output_nano_usd_per_mtok: int | None
    max_input_tokens: int | None
    max_output_tokens: int | None
    default_body: dict[str, Any] | None
    reasoning: ReasoningOut
    deployments: list[ModelDeploymentOut] = Field(
        default_factory=list,
        description=(
            "The zones that serve this model, one deployment each; empty = defined but not"
            " served anywhere."
        ),
    )
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="before")
    @classmethod
    def _from_row(cls, data: Any) -> Any:
        if isinstance(data, dict) or not hasattr(data, "reasoning_mode"):
            return data
        return {
            "id": data.id,
            "name": data.name,
            "model_type": data.model_type,
            "price_nano_usd_per_audio_second": data.price_nano_usd_per_audio_second,
            "price_input_nano_usd_per_mtok": data.price_input_nano_usd_per_mtok,
            "price_nano_usd_per_request": data.price_nano_usd_per_request,
            "price_output_nano_usd_per_mtok": data.price_output_nano_usd_per_mtok,
            "max_input_tokens": data.max_input_tokens,
            "max_output_tokens": data.max_output_tokens,
            "default_body": data.default_body,
            "reasoning": ReasoningOut(
                mode=data.reasoning_mode,
                fragments=data.reasoning_fragments,
                default_level=data.reasoning_default_level,
            ),
            "created_at": data.created_at,
            "updated_at": data.updated_at,
        }


class AliasCreate(ApiModel):
    name: ModelName
    target: uuid.UUID = Field(description="Id of a model or a router, not another alias.")


class AliasUpdate(ApiModel):
    name: ModelName | None = None
    target: uuid.UUID | None = None


class AliasOut(ReadModel):
    model_type: ModelType | None = None
    id: uuid.UUID
    name: str
    target: uuid.UUID = Field(validation_alias="target_name_id")
    target_kind: CatalogKind
    target_name: str
    unavailable_in: list[str] = Field(
        default_factory=list,
        description=(
            "Zones where the alias is absent from the snapshot because its target has no"
            " deployment there."
        ),
    )
    created_at: datetime
    updated_at: datetime


class ModelGroupCreate(ApiModel):
    name: Name
    description: str = Field(default="", max_length=2000)
    members: list[ModelName] = Field(default_factory=list)

    @field_validator("members")
    @classmethod
    def _unique_members(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(value))


class ModelGroupUpdate(ApiModel):
    """PATCH: omitted fields are unchanged; `members` replaces the whole list."""

    name: Name | None = None
    description: str | None = Field(default=None, max_length=2000)
    members: list[ModelName] | None = None

    @field_validator("members")
    @classmethod
    def _unique_members(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else list(dict.fromkeys(value))


class ModelGroupMemberOut(ReadModel):
    id: uuid.UUID = Field(description="The catalog name's id.")
    name: str = Field(description="The current callable name.")
    kind: CatalogKind = Field(description="`model`, `alias` or `router`.")
    model_type: ModelType | None = Field(
        default=None, description="The member's model type, when it resolves."
    )


class ModelGroupOut(ReadModel):
    id: uuid.UUID
    name: str
    description: str
    members: list[ModelGroupMemberOut] = Field(description="The members, sorted by name.")
    grants: int = Field(
        description="How many orgs, teams, members, service accounts and keys hold the group."
    )
    created_at: datetime
    updated_at: datetime


class CatalogEntryOut(ReadModel):
    model_type: ModelType | None = None
    id: uuid.UUID
    name: str
    kind: CatalogKind


class RetryPolicyIn(ApiModel):
    """Retries happen only before any response byte reached the client."""

    max_attempts: int | None = Field(
        default=None,
        ge=1,
        le=MAX_RETRY_ATTEMPTS,
        description="Total attempts including the first; null = gateway default (2).",
    )
    retry_on_status: list[int] = Field(
        default_factory=list,
        max_length=200,
        description="Upstream statuses that are retried; empty = 429, 502, 503, 504.",
    )
    total_timeout_ms: int = Field(
        default=0, ge=0, le=INT32_MAX, description="Bound for all attempts; 0 = none."
    )

    @field_validator("retry_on_status")
    @classmethod
    def _statuses(cls, value: list[int]) -> list[int]:
        if any(not 400 <= code <= 599 for code in value):
            raise ValueError("retry_on_status entries must be in 400..599")
        if len(set(value)) != len(value):
            raise ValueError("retry_on_status contains duplicates")
        return sorted(value)


class RetryPolicyOut(ReadModel):
    max_attempts: int | None
    retry_on_status: list[int]
    total_timeout_ms: int


Params = Annotated[dict[str, Any], Field(description="Strategy-defined settings.")]


class RouterMemberIn(ApiModel):
    model_id: uuid.UUID
    weight: int = Field(default=1, ge=0, le=INT32_MAX, description="Share under `weighted`.")
    params: Params = Field(default_factory=dict)


class RouterMemberOut(ReadModel):
    model_id: uuid.UUID
    weight: int
    params: dict[str, Any]


class TrafficSplitIn(ApiModel):
    name: str = Field(description="1..32 of [A-Za-z0-9_.-]; a metric label.")
    weight: int = Field(ge=0, le=INT32_MAX, description="Share = weight / sum(weights).")
    members: list[RouterMemberIn] = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not _SPLIT_NAME.fullmatch(value):
            raise ValueError("split name must be 1..32 characters of [A-Za-z0-9_.-]")
        return value

    @field_validator("members")
    @classmethod
    def _unique(cls, value: list[RouterMemberIn]) -> list[RouterMemberIn]:
        ids = [member.model_id for member in value]
        if len(set(ids)) != len(ids):
            raise ValueError("a split lists a model twice")
        return value


class TrafficSplitOut(ReadModel):
    name: str
    weight: int
    members: list[RouterMemberOut]


def _check_splits(value: list[TrafficSplitIn] | None) -> list[TrafficSplitIn] | None:
    if not value:
        return value
    if len(value) > MAX_SPLITS:
        raise ValueError(f"at most {MAX_SPLITS} traffic splits")
    names = [s.name for s in value]
    if len(set(names)) != len(names):
        raise ValueError("split names must be unique")
    if sum(s.weight for s in value) <= 0:
        raise ValueError("split weights must sum to more than 0")
    return value


def _sticky_header(value: str | None) -> str | None:
    if value is None:
        return None
    if not _HEADER_TOKEN.fullmatch(value):
        raise ValueError("sticky_header must be a valid HTTP header name")
    return value.lower()


StickyHeader = Annotated[str, Field(max_length=200)]
Splits = Annotated[list[TrafficSplitIn], AfterValidator(_check_splits)]


StrategyName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
# A reasoning level name: the gateway's `transform.rs` accepts the same pattern.
ReasoningLevel = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")]


class _RouterBody(ApiModel):
    @model_validator(mode="before")
    @classmethod
    def _drop_removed_fields(cls, data: Any) -> Any:
        """`session_affinity_header` no longer exists; clients still sending it are not refused."""
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if k != "session_affinity_header"}
        return data


class RouterCreate(_RouterBody):
    name: ModelName
    strategy: StrategyName = "weighted"
    params: Params = Field(default_factory=dict)
    members: list[RouterMemberIn] = Field(
        default_factory=list,
        description="Ordered models; empty exactly when traffic_split is set.",
    )
    retry: RetryPolicyIn | None = None
    fallback_model_ids: list[uuid.UUID] = Field(
        default_factory=list, description="Models tried in order once the members failed."
    )
    traffic_split: Splits = Field(default_factory=list)
    sticky: StickyBy = StickyBy.NONE
    sticky_header: StickyHeader | None = None
    session_affinity: bool = False
    # WASM strategy only: how long one `pick` may run; 0 = the gateway default (60 s).
    plugin_timeout_ms: int = Field(default=0, ge=0, le=INT32_MAX)
    reasoning_default_level: ReasoningLevel | None = None
    force: bool = _force_field()

    @field_validator("sticky_header")
    @classmethod
    def _header(cls, value: str | None) -> str | None:
        return _sticky_header(value)


class RouterUpdate(_RouterBody):
    """PATCH: omitted fields are unchanged; lists replace the stored list; `retry` and
    `sticky_header` accept null to remove the setting.
    """

    name: ModelName | None = None
    strategy: StrategyName | None = None
    params: Params | None = None
    members: list[RouterMemberIn] | None = None
    retry: RetryPolicyIn | None = None
    fallback_model_ids: list[uuid.UUID] | None = None
    traffic_split: Splits | None = None
    sticky: StickyBy | None = None
    sticky_header: StickyHeader | None = None
    session_affinity: bool | None = None
    plugin_timeout_ms: int | None = Field(default=None, ge=0, le=INT32_MAX)
    reasoning_default_level: ReasoningLevel | None = None
    force: bool = _force_field()

    @field_validator("sticky_header")
    @classmethod
    def _header(cls, value: str | None) -> str | None:
        return _sticky_header(value)


class RouterOut(ReadModel):
    model_type: ModelType | None = None
    id: uuid.UUID
    name: str
    strategy: str
    params: dict[str, Any]
    members: list[RouterMemberOut]
    retry: RetryPolicyOut | None
    fallback_model_ids: list[uuid.UUID]
    traffic_split: list[TrafficSplitOut]
    sticky: StickyBy
    sticky_header: str | None
    session_affinity: bool = Field(
        description=(
            "Route every request with a session id to the same member model. The id is"
            " `x-lumewarp-session-id`, then the first other"
            " `x-session-id` or `x-<name>-session-id` request header, then the body's"
            " `session_id`."
        )
    )
    plugin_timeout_ms: int = Field(
        description="One strategy call's timeout in ms; 0 = the gateway's 60 s default."
    )
    reasoning_default_level: str | None = Field(
        description="Level injected when a request sends no reasoning_effort; null = none."
    )
    accepted_reasoning_levels: list[str] | None = Field(
        description=("Levels every member, split member and fallback accepts; null = any level.")
    )
    unavailable_in: list[str] = Field(
        default_factory=list,
        description=(
            "Zones where the router is absent from the snapshot because none of its members"
            " (or, with a traffic split, a split has none) has a deployment there."
        ),
    )
    config_invalid: bool = Field(
        description="Stored settings fail the strategy's current schema, or nothing reports it."
    )
    config_problems: list[str]
    created_at: datetime
    updated_at: datetime


class PluginGatewayOut(ReadModel):
    gateway_id: str = Field(description="The assigned id of the gateway that reported it.")
    connected: bool
    digest: str | None = Field(description="Null when known only from its capabilities.")
    seen_at: datetime | None


class PluginOut(ReadModel):
    """A gateway plugin of any kind (docs/plugins.md).

    Everything but `zone`, `kind`, `name` and `builtin` is data from a gateway: render it as
    plain text. `uses_weight`, `needs` and `member_schema` are for router strategies only.
    """

    zone: str
    kind: PluginKind
    name: str
    title: str
    description: str
    builtin: bool
    uses_weight: bool
    needs: list[str]
    params_schema: dict[str, Any] | None = Field(
        description="Null when unusable or not reported: settings then cannot be validated here."
    )
    member_schema: dict[str, Any] | None
    schema_problems: list[str] = Field(description="Why a schema reported is not usable.")
    wasm_sha256: str = Field(description="Hex sha256 of the loaded file; empty for built-ins.")
    gateways: list[PluginGatewayOut] = Field(description="Gateways that have it, newest first.")
    missing_gateways: list[str] = Field(description="Connected gateways that do not have it.")


# --------------------------------------------------------------------------- users


class UserCreate(ApiModel):
    email: str = Field(min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")
    display_name: str = Field(default="", max_length=200)
    is_active: bool = True


class UserUpdate(ApiModel):
    email: str | None = Field(
        default=None, min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$"
    )
    display_name: str | None = Field(default=None, max_length=200)
    is_active: bool | None = None


class UserOut(ReadModel):
    id: uuid.UUID
    email: str
    display_name: str
    is_active: bool
    has_signed_in: bool = Field(
        description="Signed in through the IdP at least once; needed before an admin role."
    )
    created_at: datetime
    updated_at: datetime


class InstallationAdminOut(ReadModel):
    user_id: uuid.UUID
    email: str
    display_name: str
    is_active: bool
    role: InstallationRole
    assigned_by: uuid.UUID | None
    assigned_at: datetime


class InstallationAdminAssign(ApiModel):
    """Only `admin` can be assigned here; proxy_admin moves through transfer."""

    role: InstallationRole = InstallationRole.ADMIN


class InstallationAdminTransfer(ApiModel):
    user_id: uuid.UUID


class MeLimitsOut(ApiModel):
    """Effective rate limits for a key the caller could create in this team."""

    rpm_limit: int | None
    tpm_limit: int | None


class MeKeyLimitsOut(ApiModel):
    """The team's member-key limits and the caller's current usage of the count."""

    max_keys_per_member: int | None
    max_member_key_lifetime_seconds: int | None
    # Non-revoked user-owned keys the caller has in this team.
    key_count: int


class MeBudgetOut(ApiModel):
    """Per-scope monthly budgets and spend for the caller's key in one team.

    The team scope (`team_budget_nano_usd`, `team_spent_nano_usd`) is the team-admin view:
    it is NULL for a plain member and filled for a team admin or an installation admin.
    `remaining_nano_usd` is still the minimum across every scope that sets a budget, so a
    member sees the effective limit without learning the team's own numbers.
    """

    org_budget_nano_usd: int | None = Field(
        default=None,
        description=(
            "The org's monthly budget; NULL when the caller is not a team admin "
            "(or installation admin) or the org sets none."
        ),
    )
    org_spent_nano_usd: int | None = Field(
        default=None,
        description=(
            "The org's spend this month (sum of its teams); NULL when the caller is not a "
            "team admin (or installation admin)."
        ),
    )
    team_budget_nano_usd: int | None = Field(
        description=(
            "The team's monthly budget; NULL when the caller is not a team admin "
            "(or installation admin) or the team sets none."
        ),
    )
    team_spent_nano_usd: int | None = Field(
        description=(
            "The team's spend this month; NULL when the caller is not a team admin "
            "(or installation admin)."
        ),
    )
    member_budget_nano_usd: int | None = Field(
        description="The caller's own member budget in this team; NULL when none is set.",
    )
    member_spent_nano_usd: int = Field(
        description="The caller's spend this month in this team.",
    )
    remaining_nano_usd: int | None = Field(
        description=(
            "MIN over the scopes that set a budget; NULL when none does. Computed "
            "server-side even when a team value is not disclosed."
        ),
    )
    window_start: datetime
    window_end: datetime


class MeMcpGrantOut(ApiModel):
    """One MCP server the caller's key in this team could reach, and the tools on it."""

    server: str
    all_tools: bool
    tools: list[str] = Field(
        description="Upstream tool names (without the prefix); empty when all_tools."
    )


class EffectiveModelOut(ApiModel):
    name: str
    model_type: ModelType | None


class MeKeyRulesOut(ApiModel):
    """The key rules that apply to a key this member creates in one zone."""

    key_min_creator_role: KeyMinCreatorRole
    key_max_lifetime_seconds: int | None = Field(
        description="The effective cap for a member key: min(zone, team); null = none."
    )
    key_expiry_required: bool
    key_max_per_member: int | None = Field(
        description="The effective per-member cap in this zone: min(zone, team); null = none."
    )
    service_account_keys_allowed: bool
    user_keys_allowed: bool
    playground_allowed: bool


class MeZoneOut(ApiModel):
    """The caller's effective policy in one zone for one team."""

    zone: str
    name: str
    color: str
    limits: MeLimitsOut
    key_rules: MeKeyRulesOut
    # Non-revoked user-owned keys the caller has in this team and zone.
    key_count: int
    budget: MeBudgetOut
    playground_gateway_url: str | None = None
    gateway_public_url: str | None = None


class MeTeamOut(ApiModel):
    typed_models: list[EffectiveModelOut] = Field(default_factory=list)
    team_id: uuid.UUID
    team_name: str
    # The role the caller acts with: `admin` for a direct admin and for an inherited one.
    role: TeamRole
    # Set when the caller administers the team from above (an installation admin, or an
    # admin of the team's org), whether or not they are also a direct member.
    inherited_from: InheritedFrom | None = None
    # Whether the caller holds a direct membership; an inherited-only team is false.
    direct: bool = True
    # Effective names the caller may call, already narrowed by their member policy. For a
    # universal grant this lists the current catalog; `all_models` also covers names added
    # later. Never the team's full list when the member is narrower.
    models: list[str]
    all_models: bool
    # MCP and A2A access, resolved by the same one resolver as `models`: universal means
    # every live server/agent and is also true for ones added later.
    mcp_servers: list[MeMcpGrantOut]
    all_mcp: bool
    agents: list[str]
    all_agents: bool
    # The default zone's values, kept for convenience; `by_zone` is authoritative.
    limits: MeLimitsOut
    key_limits: MeKeyLimitsOut
    budget: MeBudgetOut
    # Every live zone: effective limits, key rules, key count and remaining budget.
    by_zone: dict[str, MeZoneOut] = Field(default_factory=dict)


class MeOrgOut(ApiModel):
    """An org the caller administers directly (`admin_orgs`).

    Its teams are administered by inheritance and appear in `MeOut.teams` with
    `inherited_from` set.
    """

    id: uuid.UUID
    name: str


class MeOut(ApiModel):
    version: str = Field(
        description="The control-plane build; the GitHub release tag is `v<version>`."
    )
    kind: str
    user_id: uuid.UUID | None
    email: str | None
    display_name: str
    # Compatibility flag: true for proxy_admin, admin and break-glass.
    is_admin: bool
    installation_role: InstallationRole | None = None
    authz_unavailable: bool = False
    manages_grants: bool
    # Every team the caller may own keys in: direct memberships, plus every team an
    # installation admin or org admin administers by inheritance (`inherited_from`).
    teams: list[MeTeamOut]
    # Orgs the caller administers. An installation admin administers every org and does
    # not need this list; break-glass has no user and gets an empty one.
    admin_orgs: list[MeOrgOut] = Field(default_factory=list)


class TokenCreate(ApiModel):
    name: Name
    expires_at: datetime | None = None

    @field_validator("expires_at")
    @classmethod
    def _aware_expiry(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("expires_at must include a timezone")
        return _future(value)


class TokenOut(ReadModel):
    id: uuid.UUID
    name: str
    display_prefix: str
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None


class TokenCreated(ApiModel):
    token: TokenOut
    secret: str


# --------------------------------------------------------------------------- usage


class UsageNameOut(ApiModel):
    """Current catalog name, or the recorded spelling if the item no longer exists."""

    id: uuid.UUID | None = None
    name: str


class UsageTotalsOut(ApiModel):
    """Ungrouped amounts over one range (`compare=previous`)."""

    requests: int = Field(description="Requests in the range.")
    prompt_tokens: int = Field(description="Summed input tokens.")
    completion_tokens: int = Field(description="Summed output tokens.")
    total_tokens: int = Field(description="Input plus output tokens.")
    audio_ms: int = Field(description="Summed transcription audio duration in ms.")
    cost_nano_usd: int = Field(description="Summed cost in nano-USD.")
    unknown_cost_count: int = Field(description="Requests whose cost is unknown.")
    error_count: int = Field(description="Requests that failed (outcome or 4xx/5xx).")
    total_duration_ms: int = Field(description="Summed request duration in ms.")
    fallback_count: int = Field(description="Requests served by a fallback model.")
    retried_count: int = Field(description="Requests with more than one upstream attempt.")
    p50_duration_ms: float | None = Field(
        description="Median request duration in ms; null when the range has no rows."
    )
    p95_duration_ms: float | None = Field(
        description="95th percentile request duration in ms; null when the range has no rows."
    )
    p99_duration_ms: float | None = Field(
        description="99th percentile request duration in ms; null when the range has no rows."
    )


class UsageRowOut(ApiModel):
    """Aggregated usage with current catalog names and immutable upstream names.

    Singular model/alias/router/upstream_model fields are set for one distinct
    value; mixed groups use lists. Empty string means no provenance; null means
    mixed/not collected. Lists omit empty values. Model grouping collects all refs;
    alias/router grouping collects its refs and Served by; upstream-model grouping
    collects Served by. Default/scope-only grouping does not collect catalog refs.

    `called` is the catalog identity of what the client called (the alias, else the
    router, else the model), labelled with its current name; `called_kind` says which
    and `called_names` lists every literal spelling seen, so a rename merges. Names the
    catalog does not have merge into one `Others` row of kind `unknown`. `status_class`
    buckets the HTTP status, `outcome` is the gateway outcome and `fallback` is the
    grouped fallback flag. `date` is the calendar day in the query's `tz`, and `hour` is
    the aware instant of that zone's one-hour bucket start (serialized in UTC).

    `error_count` and `total_duration_ms` describe how the group's requests ended
    (an error outcome, or a 4xx/5xx status that is not a client cancellation;
    summed duration, so the mean is the sum over `requests`). The LLM tabs
    ignore them; the MCP and A2A tabs read them in place of tokens and cost. The
    monthly totals fast path (LLM requests only) reports both as 0, and its
    percentile amounts as null.
    """

    zone: str | None = Field(
        default=None, description="The request zone; null when the row is not grouped by zone."
    )
    endpoint: str | None = None
    model_type: ModelType | None = None
    audio_ms: int = 0
    date: date_type | None = Field(
        default=None,
        description="Calendar day in the query's `tz`; only when `day` is grouped.",
    )
    hour: datetime | None = Field(
        default=None,
        description=(
            "Aware instant of the one-hour bucket start of the query's `tz`, serialized in"
            " UTC; only when `hour` is grouped."
        ),
    )
    kind: TrafficKind | None = None
    target: str | None = None
    method: str | None = None
    tool: str | None = None
    requested: str | None = None
    called: str | None = Field(
        default=None,
        description=(
            "Current name of the called catalog item; only when `called` is grouped."
            " Names without a live catalog item are merged under `Others`."
        ),
    )
    called_kind: Literal["model", "alias", "router", "unknown"] | None = Field(
        default=None,
        description=(
            "What the called name is: `alias` wins over the `router` behind it, then"
            " `model`; `unknown` is the merged `Others` row of names no live catalog item matched."
        ),
    )
    called_names: list[str] = Field(
        default_factory=list,
        description=(
            "Literal called spellings in the group, so a rename merges into one row; at most 50"
            " for the `Others` row."
        ),
    )
    model: str | None = None
    model_id: uuid.UUID | None = None
    upstream_model: str | None = None
    alias: str | None = None
    alias_id: uuid.UUID | None = None
    router: str | None = None
    router_id: uuid.UUID | None = None
    status_class: Literal["2xx", "4xx", "5xx", "other"] | None = Field(
        default=None,
        description="HTTP status bucket; only when `status_class` is grouped. 429 is 4xx.",
    )
    outcome: RequestOutcome | None = Field(
        default=None, description="Gateway request outcome; only when `outcome` is grouped."
    )
    fallback: bool | None = Field(
        default=None, description="The grouped fallback flag; only when `fallback` is grouped."
    )
    upstream_models: list[str] = Field(default_factory=list)
    via_aliases: list[UsageNameOut] = Field(default_factory=list)
    via_routers: list[UsageNameOut] = Field(default_factory=list)
    served_by: list[UsageNameOut] = Field(default_factory=list)
    team_id: uuid.UUID | None = None
    owner_kind: KeyOwnerKind | None = None
    owner_id: uuid.UUID | None = None
    key_id: uuid.UUID | None = None
    key: KeyRefOut | None = Field(
        default=None, description="The key when `key` is in `group_by`; null otherwise."
    )
    requests: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_nano_usd: int
    unknown_cost_count: int
    error_count: int = 0
    total_duration_ms: int = 0
    fallback_count: int = Field(default=0, description="Requests served by a fallback model.")
    retried_count: int = Field(
        default=0, description="Requests with more than one upstream attempt."
    )
    p50_duration_ms: float | None = Field(
        default=None,
        description="Median request duration in ms; null on the monthly totals fast path.",
    )
    p95_duration_ms: float | None = Field(
        default=None,
        description="95th percentile request duration in ms; null on the monthly totals fast path.",
    )
    p99_duration_ms: float | None = Field(
        default=None,
        description="99th percentile request duration in ms; null on the monthly totals fast path.",
    )


class UsagePage(Page[UsageRowOut]):
    """One page of usage rows plus the previous range's ungrouped totals."""

    previous: UsageTotalsOut | None = Field(
        default=None,
        description=(
            "Ungrouped totals of the equal-length range immediately before `from`;"
            " null unless `compare=previous`."
        ),
    )


class UsageLeaderboardRowOut(ApiModel):
    """One ranked row of `GET /usage/leaderboard`.

    `label` always names the row: the called name for `by=requested`, the key's name for a
    readable key and the owner's name for a readable owner. A key or owner the caller may not
    read is anonymised to `Key #<rank>` / `Member #<rank>` and its id and ref stay null, so an
    unreadable identity never leaks. `is_me` marks the caller's own owner row.
    """

    rank: int = Field(description="1-based position, ordered by total tokens, then cost.")
    zone: str | None = Field(
        default=None,
        description=(
            "The zone this row was ranked in; null when no `zone` filter was given and the"
            " row merges every zone of that identity."
        ),
    )
    label: str = Field(
        description=(
            "What the row names: the called name, the key's name or the owner's name; an"
            " unreadable key or owner is `Key #<rank>` or `Member #<rank>`."
        )
    )
    requested: str | None = Field(
        default=None, description="The literal called name; only for `by=requested`."
    )
    called: str | None = Field(
        default=None,
        description=(
            "The called catalog item's current name, or `Others` for the merged names without"
            " a live catalog item; only for `by=called`."
        ),
    )
    called_kind: Literal["model", "alias", "router", "unknown"] | None = Field(
        default=None,
        description="What the called item is, `unknown` for `Others`; only for `by=called`.",
    )
    team_id: uuid.UUID | None = Field(
        default=None,
        description="The row's team for `by=key` and `by=owner`; null for `by=requested`.",
    )
    key: KeyRefOut | None = Field(
        default=None,
        description=(
            "The key for `by=key` when the caller may read it (installation admin, team"
            " admin, or its user owner); null otherwise and for every other board."
        ),
    )
    owner_kind: KeyOwnerKind | None = Field(
        default=None,
        description=(
            "`user` or `service_account` for `by=owner` when the caller may read it; null"
            " otherwise and for every other board."
        ),
    )
    owner_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "The owner's id for `by=owner` when the caller may read it (installation admin,"
            " the team's admin, or the owner themself); null otherwise."
        ),
    )
    is_me: bool = Field(
        default=False,
        description="True only for the caller's own row on `by=owner`.",
    )
    requests: int = Field(description="Requests in the group.")
    prompt_tokens: int = Field(description="Summed input tokens.")
    completion_tokens: int = Field(description="Summed output tokens.")
    total_tokens: int = Field(description="Input plus output tokens; the ranking key.")
    cost_nano_usd: int = Field(description="Summed cost in nano-USD; the tie-break.")
    unknown_cost_count: int = Field(
        description="Requests whose cost is unknown (no price on the served model)."
    )


class UsageEventOut(ReadModel):
    """Optional recent-event view (`include_events=1`), never the default list."""

    audio_ms: int

    request_id: uuid.UUID
    ts: datetime
    key_id: uuid.UUID
    team_id: uuid.UUID
    owner_kind: KeyOwnerKind
    owner_id: uuid.UUID
    requested: str
    model: str
    model_id: uuid.UUID | None = None
    alias: str
    alias_id: uuid.UUID | None = None
    router: str
    router_id: uuid.UUID | None = None
    upstream: str
    upstream_model: str
    fallback: bool
    attempts: int
    endpoint: str
    status: int
    stream: bool
    prompt_tokens: int
    completion_tokens: int
    cost_nano_usd: int
    usage_state: UsageState
    outcome: RequestOutcome
    guardrail_action: str | None = None
    guardrail_name: str | None = None


# --------------------------------------------------------------------------- audit


class AuditOut(ReadModel):
    id: int
    ts: datetime
    actor_type: str
    actor_id: str | None
    via: Literal["session", "pat", "mcp"] | None = Field(
        default=None,
        description=(
            "How the caller authenticated: a browser session, a personal access token, or a"
            " token through the control plane's MCP server. Null for gateway and system"
            " events and for events recorded before this field existed."
        ),
    )
    action: str
    resource_type: str
    resource_id: str | None
    key: KeyRefOut | None = Field(
        default=None,
        description=(
            "For a `resource_type` of `key`: the key's ref; null for other resources and"
            " when its row no longer exists."
        ),
    )
    team_id: uuid.UUID | None
    org_id: uuid.UUID | None
    details: dict[str, Any]


# --------------------------------------------------------------------------- zones


# The fixed palette a zone may pick its colour from; the UI maps each to a CSS token.
ZoneColor = Literal["gray", "blue", "green", "amber", "red", "violet"]


def _zone_id(value: str) -> str:
    """A zone id: a URL and CLI-safe slug, the gateway's on-disk snapshot key."""
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", value):
        raise ValueError("must match ^[a-z][a-z0-9-]{0,62}$")
    return value


ZoneId = Annotated[str, AfterValidator(_zone_id)]


class ZoneKeyRules(ApiModel):
    """The key rules a zone applies to keys created in it."""

    key_min_creator_role: KeyMinCreatorRole = Field(default=KeyMinCreatorRole.MEMBER)
    key_max_lifetime_seconds: int | None = Field(default=None, gt=0)
    key_expiry_required: bool = False
    key_max_per_member: int | None = Field(default=None, gt=0)
    service_account_keys_allowed: bool = True
    user_keys_allowed: bool = True
    playground_allowed: bool = True


class ZoneUpdate(ApiModel):
    """Only the supplied fields change. `id` is immutable."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    color: ZoneColor | None = None
    playground_gateway_url: str | None = None
    gateway_public_url: str | None = None
    key_min_creator_role: KeyMinCreatorRole | None = None
    key_max_lifetime_seconds: int | None = Field(default=None, gt=0)
    key_expiry_required: bool | None = None
    key_max_per_member: int | None = Field(default=None, gt=0)
    service_account_keys_allowed: bool | None = None
    user_keys_allowed: bool | None = None
    playground_allowed: bool | None = None


class ZoneOut(ReadModel):
    id: str
    name: str
    is_default: bool
    color: str
    archived_at: datetime | None
    created_at: datetime
    playground_gateway_url: str | None
    gateway_public_url: str | None
    key_min_creator_role: KeyMinCreatorRole
    key_max_lifetime_seconds: int | None
    key_expiry_required: bool
    key_max_per_member: int | None
    service_account_keys_allowed: bool
    user_keys_allowed: bool
    playground_allowed: bool
    token_configured: bool = Field(
        description=(
            "The environment has a `LUMEWARP_GATEWAY_ZONE_<ID>_TOKEN` for this zone, so a"
            " gateway can connect."
        )
    )


# --------------------------------------------------------------------------- gateways/config


class ConfigWarningOut(ReadModel):
    """A configuration problem a gateway accepted with a version (proto `ConfigWarning`)."""

    kind: str = Field(
        description="Fixed warning class; `credential_missing` is the one the API joins on."
    )
    name: str = Field(
        description=(
            "The entity as `<target>:<name>`, target `upstream`, `mcp` or `a2a`, so one"
            " namespace holds all three."
        )
    )
    reason: str = Field(description="Short human explanation; never a credential.")


class GatewayOut(ApiModel):
    """One gateway stream: its id, version and status."""

    zone: str = Field(description="Config zone this gateway serves (`x-lumewarp-zone`).")
    gateway_id: str = Field(
        description="The id the control plane assigned in `Welcome`; one stream, one id."
    )
    connected: bool = Field(description="Its config stream is open.")
    peer: str | None = Field(description="gRPC peer of the stream, as the control plane sees it.")
    gateway_version: str = Field(description="The gateway build it reported in Hello.")
    capabilities: list[str] = Field(description="Capabilities its latest Hello advertises.")
    acked_version: int | None = Field(
        description=(
            "Config version it ACKed last, or the version its Hello proved it holds; null until"
            " one of those (a fresh gateway with no snapshot stays null)."
        )
    )
    pending_version: int | None = Field(
        description="Version sent and not yet answered; null when it is up to date."
    )
    last_nack_version: int | None = Field(
        description="Version it NACKed last; null after it ACKs one."
    )
    last_nack_code: str | None = Field(description="The NACK code it sent for that version.")
    last_nack_reason: str | None = Field(description="The control plane's reading of that code.")
    connected_at: datetime | None = Field(description="When this stream connected.")
    disconnected_at: datetime | None = Field(
        description="When the stream ended; null while connected."
    )
    last_seen_at: datetime | None = Field(description="Last status write of this gateway.")
    shared_limits_enabled: bool = Field(
        description="`Hello.shared_limits.enabled`: it shares rate-limit counters."
    )
    shared_limits_namespace: str = Field(
        description="`Hello.shared_limits.namespace`; empty while sharing is off."
    )
    config_warnings: list[ConfigWarningOut] = Field(
        description=(
            "Warnings of the version it serves: last from an ACK, before that from its"
            " Hello; empty when none."
        )
    )
    visible_env: list[str] = Field(
        description=(
            "Env var names its process can see that the snapshot references; names only,"
            " never values."
        )
    )


class ConfigVersionOut(ApiModel):
    zone: str
    version: int
    digest: str
    size_bytes: int
    key_count: int
    source_revision: int
    kind: str
    rollback_of_version: int | None
    created_at: datetime
    compacted_at: datetime | None
    quarantined: bool = Field(
        description="A gateway rejected this version, so it is withheld from the whole zone."
    )


class RollbackCreate(ApiModel):
    version: int = Field(gt=0)
    zone: ZoneId | None = None
    force: bool = _force_field()


class RollbackOut(ApiModel):
    version: int


class UpstreamModelInfoOut(ReadModel):
    id: str
    max_input_tokens: int | None = Field(
        description=(
            "Context window the upstream reports (vLLM max_model_len, or context_length /"
            " context_window / max_input_tokens); null when it reports none."
        )
    )
    max_output_tokens: int | None = Field(
        description=(
            "Output limit the upstream reports (max_output_tokens / max_completion_tokens);"
            " otherwise the context window, which no completion can exceed; null when"
            " neither is reported."
        )
    )


class UpstreamModelsOut(ReadModel):
    models: list[UpstreamModelInfoOut]


class ProbeOut(ReadModel):
    url: str = Field(
        description=(
            "The URL probed: for an upstream probe, the health check URL when one applies (a"
            " saved upstream's `health_url` only with a periodic health check, an unsaved"
            " form's `health_url` as sent), else `<base_url>/models`; for a model probe, the"
            " model type's endpoint."
        )
    )
    ok: bool = Field(description="2xx within the timeout.")
    status: int | None = Field(description="HTTP status; null when no response arrived.")
    latency_ms: int
    error: str | None = Field(
        description=(
            "Why the probe failed: a fixed gateway error class (such as `connect`, `timeout`,"
            " `not_found` or `config`) or the control plane's reason when it probed directly;"
            " null on success and when `status` carries a non-2xx answer. Never the response"
            " body."
        )
    )
    gateway_id: str | None = Field(
        default=None,
        description="The gateway that ran the probe; null when the control plane probed directly.",
    )


class UpstreamTestIn(ApiModel):
    """The upstream form as it stands, saved or not."""

    base_url: str = Field(min_length=1)
    api_key: SecretStr | None = Field(
        default=None,
        min_length=1,
        max_length=4096,
        description="A key typed in the form; used once, never stored.",
    )
    api_key_ref: str | None = Field(default=None, max_length=200)
    auth: UpstreamAuthIn | None = Field(
        default=None,
        description=(
            "A WASM auth plugin named by the form; it cannot be probed from the control"
            " plane, so save the upstream first and test it from there."
        ),
    )
    upstream_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "A saved upstream: its stored key is used when no other is given, the zone is"
            " its zone, and the result is kept on it when the form matches it."
        ),
    )
    zone: ZoneId | None = Field(
        default=None,
        description=(
            "Zone of the unsaved upstream when no `upstream_id` is given; null = the default"
            " zone. The control plane probes directly only its own zone; another zone is 422"
            " — save the upstream and use its saved Test now."
        ),
    )
    health_url: str | None = Field(default=None, max_length=2000)

    @field_validator("base_url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        return _base_url(value)  # type: ignore[return-value]

    @field_validator("api_key_ref")
    @classmethod
    def _check_api_key_ref(cls, value: str | None) -> str | None:
        return _env_name(value)

    @field_validator("api_key")
    @classmethod
    def _check_api_key(cls, value: SecretStr | None) -> SecretStr | None:
        return _api_key(value)

    _check_health_url = field_validator("health_url")(_health_url)

    @model_validator(mode="after")
    def _one_credential(self) -> UpstreamTestIn:
        if self.api_key is not None and self.api_key_ref is not None:
            raise ValueError("set api_key or api_key_ref, not both")
        if self.auth is not None and (self.api_key is not None or self.api_key_ref is not None):
            raise ValueError("set auth or an API key, not both")
        return self


class ModelTestIn(ApiModel):
    """The model form as it stands, saved or not."""

    model_type: ModelType

    upstream_id: uuid.UUID
    upstream_model: str = Field(min_length=1, max_length=400)
    default_body: dict[str, Any] | None = None
    model_id: uuid.UUID | None = Field(
        default=None,
        description="A saved model; the result is kept on it when the form matches it.",
    )
    zone: ZoneId | None = Field(
        default=None,
        description=(
            "With `model_id`: the deployment whose Test now result this is; null = do not"
            " record it."
        ),
    )

    @field_validator("default_body")
    @classmethod
    def _check_default_body(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return _body_object(value, "default_body") or None

    @model_validator(mode="after")
    def _type_settings(self) -> ModelTestIn:
        if self.model_type in (ModelType.TRANSCRIPTION, ModelType.PASSTHROUGH) and (
            self.default_body is not None
        ):
            raise ValueError(f"default_body is not allowed on {self.model_type.value} models")
        return self


class ModelTestOut(ReadModel):
    credential: Literal["plugin", "stored", "env", "env_unset", "none"] = Field(
        description=(
            "How the credential is obtained: a WASM auth plugin, the saved upstream's"
            " stored key, its `api_key_ref` environment variable (in the control plane for a"
            " direct unsaved probe, where a missing variable is `env_unset`; resolved by the"
            " gateway for a saved probe), or none."
        )
    )
    probe: ProbeOut
    reply: str | None = Field(
        description=(
            "The start of the model's answer (at most 200 characters), on success; null"
            " when a gateway ran the probe (every saved deployment test), since no response"
            " body leaves it."
        )
    )


class UpstreamTestOut(ReadModel):
    credential: Literal["plugin", "entered", "stored", "env", "env_unset", "none"] = Field(
        description=(
            "How the credential is obtained: a WASM auth plugin, a key typed in the form"
            " (`entered`), the saved upstream's stored key, its `api_key_ref` environment"
            " variable (in the control plane for a direct unsaved probe, where a missing"
            " variable is `env_unset`; resolved by the gateway for a saved probe), or none."
        )
    )
    probe: ProbeOut


# --------------------------------------------------------------------------- mcp / a2a


def _no_separator(value: str) -> str:
    """L4: the aggregated endpoint splits a tool name at the first "__", so a server or
    agent name may not contain one (the database enforces the same rule).
    """
    if "__" in value:
        raise ValueError('must not contain "__" (the tool name separator)')
    return value


# `^[a-z][a-z0-9_-]{0,62}$` without "__": the gateway's rule for a server or agent name.
TargetName = Annotated[
    str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$"), AfterValidator(_no_separator)
]
AuthPluginName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
MAX_CARD_BYTES = 64 * 1024
MAX_TIMEOUT_MS = 10 * 60 * 1000


def _target_url(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if problem := target_url_problem(value):
        raise ValueError(f"url {problem}")
    return value


def _card_url(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    value = value.strip()
    if problem := card_url_problem(value):
        raise ValueError(f"card_url {problem}")
    return value


def _card_json(value: str | None) -> str | None:
    """A pasted Agent Card: a JSON object of at most 64 KiB, stored as text."""
    if value is None:
        return None
    value = value.strip()
    if not value:
        return ""
    if len(value.encode("utf-8")) > MAX_CARD_BYTES:
        raise ValueError("card_json exceeds 64 KiB")
    try:
        card = json.loads(value)
    except (ValueError, RecursionError) as exc:
        raise ValueError("card_json must be a JSON object") from exc
    if not isinstance(card, dict):
        raise ValueError("card_json must be a JSON object")
    return value


_SECRET_DOC = (
    "Bearer token for static_bearer, stored sealed with LUMEWARP_ENCRYPTION_KEY under the"
    " upstream-auth info and never returned. Mutually exclusive with secret_ref."
)


class TargetAuthIn(ApiModel):
    """The outbound auth of an MCP server or A2A agent (proto `UpstreamAuth`).

    `plugin` is a built-in (`none`, `static_bearer`, `passthrough`) or a WASM upstream-auth
    plugin a gateway reports, with its `params`. Only `static_bearer` carries a credential:
    the name of an env var on the gateway (`secret_ref`) or a token sealed here (`secret`).
    A WASM plugin reads its own secrets from the gateway environment, so it takes neither.
    """

    plugin: AuthPluginName = "none"
    params: Params = Field(default_factory=dict)
    secret_ref: str | None = Field(default=None, max_length=200)
    secret: SecretStr | None = Field(default=None, min_length=1, max_length=4096)
    # WASM plugin only: how long one call may run; 0 = the gateway default (60 s).
    timeout_ms: int = Field(default=0, ge=0, le=INT32_MAX)

    _check_secret_ref = field_validator("secret_ref")(_env_name)
    _check_secret = field_validator("secret")(_api_key)

    @model_validator(mode="after")
    def _credential_source(self) -> TargetAuthIn:
        if self.plugin == "static_bearer":
            if (self.secret_ref is None) == (self.secret is None):
                raise ValueError("static_bearer needs exactly one of secret_ref or secret")
        elif self.secret_ref is not None or self.secret is not None:
            raise ValueError(f"{self.plugin} takes no credential; only static_bearer does")
        return self


class PluginRefIn(ApiModel):
    plugin: AuthPluginName
    params: Params = Field(default_factory=dict)
    # WASM plugin only: how long one call may run; 0 = the gateway default (60 s).
    timeout_ms: int = Field(default=0, ge=0, le=INT32_MAX)


class McpServerCreate(ApiModel):
    name: TargetName
    zone: ZoneId | None = Field(
        default=None, description="Config zone the server belongs to; null = the default zone."
    )
    url: str = Field(min_length=1, max_length=2000)
    auth: TargetAuthIn = Field(default_factory=TargetAuthIn)
    # Per upstream request; 0 = the gateway default (30 s).
    timeout_ms: int = Field(default=0, ge=0, le=INT32_MAX)
    review_mode: McpReviewMode = McpReviewMode.TOFU
    force: bool = _force_field()

    _check_url = field_validator("url")(_target_url)


class McpServerUpdate(ApiModel):
    """PATCH: omitted fields are unchanged. `auth` replaces the whole outbound auth."""

    name: TargetName | None = None
    url: str | None = Field(default=None, min_length=1, max_length=2000)
    auth: TargetAuthIn | None = None
    timeout_ms: int | None = Field(default=None, ge=0, le=INT32_MAX)
    review_mode: McpReviewMode | None = None
    force: bool = _force_field()

    _check_url = field_validator("url")(_target_url)


class McpServerOut(ReadModel):
    id: uuid.UUID
    zone: str
    name: str
    url: str
    auth: PluginRefOut
    secret_ref: str | None = Field(
        description="Name of the gateway's env var holding the token; never the value."
    )
    secret_set: bool = Field(description="A sealed token is stored (its value is never returned).")
    timeout_ms: int
    review_mode: McpReviewMode
    definitions: dict[str, int] = Field(
        description="Definition counts by review state: approved, pending, rejected."
    )
    config_invalid: bool = Field(
        description="The auth plugin or its settings cannot be served by the gateways today."
    )
    config_problems: list[str]
    credential_missing_gateways: list[str] = Field(
        description=(
            "Connected gateways in its zone that report a missing credential for this"
            " server; empty when none."
        )
    )
    created_at: datetime
    updated_at: datetime


class McpDefinitionOut(ApiModel):
    id: uuid.UUID
    server_id: uuid.UUID
    kind: McpDefinitionKind
    name: str
    hash: str = Field(description="sha256 of the canonical definition, hex.")
    definition_json: str = Field(description="Canonical projection the hash covers; plain text.")
    state: McpDefinitionState
    first_seen_at: datetime
    last_seen_at: datetime
    decided_by_user_id: uuid.UUID | None
    decided_at: datetime | None


class McpDiscoverIn(ApiModel):
    """One `tools/list`/`prompts/list` from the control plane, with a token used once.

    Give `server_id` to record the result as observed definitions of that server (the same
    rules as a gateway report). Without it nothing is stored, and nothing is stored either
    for a URL other than the saved one or when the server changed while the call ran. A
    server whose auth is a WASM plugin cannot be discovered here.
    """

    url: str = Field(min_length=1, max_length=2000)
    server_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "Record the result against this saved server; its stored credential is used when"
            " no token is given."
        ),
    )
    token: SecretStr | None = Field(
        default=None,
        min_length=1,
        max_length=4096,
        description="A token typed in the form: used once, never stored, never audited.",
    )
    timeout_ms: int = Field(default=10000, ge=1000, le=120_000)

    _check_url = field_validator("url")(_target_url)
    _check_token = field_validator("token")(_api_key)


class McpDiscoveredOut(ApiModel):
    kind: McpDefinitionKind
    name: str
    hash: str
    definition_json: str
    state: Literal["approved", "pending", "rejected", "unrecorded"] = Field(
        description=(
            "The state after recording; 'unrecorded' when nothing was recorded (no server_id,"
            " a URL other than the saved one, a configuration that changed meanwhile, or an"
            " item the database cannot store)."
        )
    )


class McpDiscoverOut(ApiModel):
    credential: Literal["entered", "stored", "env", "env_unset", "none"] = Field(
        description=(
            "Where the token came from: typed in the form, the saved server's sealed token,"
            " the control plane's own env var, that env var missing here, or none."
        )
    )
    server_id: uuid.UUID | None
    server: str | None
    protocol_version: str
    tools: list[McpDiscoveredOut]
    prompts: list[McpDiscoveredOut]
    truncated: bool = Field(description="The plan's per-server bound stopped the listing.")
    recorded: bool = Field(
        description=(
            "Whether the result was recorded against the saved server. False means the"
            " states above are 'unrecorded'."
        )
    )


class A2aAgentCreate(ApiModel):
    name: TargetName
    zone: ZoneId | None = Field(
        default=None, description="Config zone the agent belongs to; null = the default zone."
    )
    url: str = Field(min_length=1, max_length=2000)
    card_url: str | None = Field(default=None, max_length=2000)
    auth: TargetAuthIn = Field(default_factory=TargetAuthIn)
    middleware: PluginRefIn | None = None
    timeout_ms: int = Field(default=0, ge=0, le=INT32_MAX)
    card_json: str | None = Field(
        default=None, description="A pasted Agent Card (JSON object, at most 64 KiB)."
    )
    force: bool = _force_field()

    _check_url = field_validator("url")(_target_url)
    _check_card_url = field_validator("card_url")(_card_url)
    _check_card_json = field_validator("card_json")(_card_json)


class A2aAgentUpdate(ApiModel):
    """PATCH: omitted fields are unchanged; null clears `card_url`, `middleware` or the
    pasted `card_json`. `auth` replaces the whole outbound auth."""

    name: TargetName | None = None
    url: str | None = Field(default=None, min_length=1, max_length=2000)
    card_url: str | None = Field(default=None, max_length=2000)
    auth: TargetAuthIn | None = None
    middleware: PluginRefIn | None = None
    timeout_ms: int | None = Field(default=None, ge=0, le=INT32_MAX)
    card_json: str | None = Field(default=None)
    force: bool = _force_field()

    _check_url = field_validator("url")(_target_url)
    _check_card_url = field_validator("card_url")(_card_url)
    _check_card_json = field_validator("card_json")(_card_json)


class A2aAgentOut(ReadModel):
    id: uuid.UUID
    zone: str
    name: str
    url: str
    card_url: str = Field(description="Empty = the gateway derives it from `url`.")
    auth: PluginRefOut
    secret_ref: str | None
    secret_set: bool
    middleware: PluginRefOut | None
    timeout_ms: int
    card_json: str = Field(description="Pasted card served until the gateway fetched one.")
    last_card_json: str = Field(description="Newest card a gateway fetched, as text.")
    last_card_error: str = Field(description="Newest fetch error, empty on success.")
    last_card_at: datetime | None
    config_invalid: bool
    config_problems: list[str]
    credential_missing_gateways: list[str] = Field(
        description=(
            "Connected gateways in its zone that report a missing credential for this"
            " agent; empty when none."
        )
    )
    created_at: datetime
    updated_at: datetime


# --------------------------------------------------------------------------- guardrails


class GuardrailCreate(ApiModel):
    """A request-path check: a WASM `llm-middleware` plugin the gateway runs before routing.

    The definition is global; it reaches a gateway only through an attachment in that
    gateway's zone. `plugin` and `params` are validated against the schema every connected
    gateway of the zone reported (`force` saves past a gateway that lacks it).
    """

    name: Name
    mode: GuardrailMode = Field(
        default=GuardrailMode.ENFORCE,
        description=(
            "`enforce` answers a deny with 400 and applies a rewrite; `monitor` records the"
            " decision and continues unchanged."
        ),
    )
    plugin: AuthPluginName = Field(description="A WASM llm-middleware plugin from `GET /plugins`.")
    params: Params = Field(default_factory=dict)
    timeout_ms: int = Field(
        default=0,
        ge=0,
        le=INT32_MAX,
        description="One on-request call's timeout in ms; 0 = the gateway's 60 s default.",
    )
    on_error: GuardrailOnError = Field(
        default=GuardrailOnError.FAIL_CLOSED,
        description=(
            "A failed call: `fail_closed` answers 503 guardrail_unavailable, `fail_open`"
            " records it and continues without this guardrail."
        ),
    )
    max_body_bytes: int = Field(
        default=4 * 1024 * 1024,
        ge=1,
        le=32 * 1024 * 1024,
        description=(
            "A larger request body is not passed to the plugin and counts as a failed call."
        ),
    )
    force: bool = _force_field()


class GuardrailUpdate(ApiModel):
    """PATCH: omitted fields are unchanged; `params` replaces the whole object."""

    name: Name | None = None
    mode: GuardrailMode | None = None
    plugin: AuthPluginName | None = None
    params: Params | None = None
    timeout_ms: int | None = Field(default=None, ge=0, le=INT32_MAX)
    on_error: GuardrailOnError | None = None
    max_body_bytes: int | None = Field(default=None, ge=1, le=32 * 1024 * 1024)
    force: bool = _force_field()


class GuardrailOut(ReadModel):
    id: uuid.UUID
    name: str
    mode: GuardrailMode
    plugin: PluginRefOut
    on_error: GuardrailOnError
    max_body_bytes: int
    attachments: int = Field(
        description="How many orgs, teams, keys and catalog names it is attached to."
    )
    attachment_id: uuid.UUID | None = Field(
        default=None,
        description=(
            "The binding's id when listed for one scope (`GET /guardrail-attachments`), so the"
            " scope's administrator can detach it; null elsewhere."
        ),
    )
    created_at: datetime
    updated_at: datetime


class GuardrailAttachmentCreate(ApiModel):
    """Bind one guardrail to exactly one scope in one zone."""

    zone: ZoneId | None = Field(
        default=None, description="Config zone the binding applies in; null = the default zone."
    )
    org_id: uuid.UUID | None = Field(default=None, description="Attach to an org in the zone.")
    team_id: uuid.UUID | None = Field(default=None, description="Attach to a team in the zone.")
    key_id: uuid.UUID | None = Field(
        default=None, description="Attach to a key; the key must belong to the zone."
    )
    name_id: uuid.UUID | None = Field(
        default=None,
        description="Attach to a catalog name (a model, alias or router) by name id.",
    )

    force: bool = Field(
        default=False,
        description=(
            "Attach even when a gateway of this zone has not reported the guardrail's plugin;"
            " those gateways refuse every new config version until they load it."
        ),
    )

    @model_validator(mode="after")
    def _one_scope(self) -> GuardrailAttachmentCreate:
        scopes = (self.org_id, self.team_id, self.key_id, self.name_id)
        if sum(scope is not None for scope in scopes) != 1:
            raise ValueError("set exactly one of org_id, team_id, key_id and name_id")
        return self


class GuardrailAttachmentOut(ReadModel):
    id: uuid.UUID
    guardrail_id: uuid.UUID
    zone: str
    org_id: uuid.UUID | None = None
    team_id: uuid.UUID | None = None
    key_id: uuid.UUID | None = None
    name_id: uuid.UUID | None = None
    created_at: datetime
