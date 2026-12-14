"""Environment-driven settings for the service."""

from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict

from .identity import IdentityConfig
from .principals import PrincipalError, validate_http_principal


DEFAULT_DATABASE_URL = "postgresql://memoramum:memoramum@127.0.0.1:5432/memoramum"
DEFAULT_ATTESTATION_KEY = "dev-attestation-key"
MIN_SECRET_LENGTH = 32
_PRODUCTION_SECRET = re.compile(rf"[A-Za-z0-9._~+/-]{{{MIN_SECRET_LENGTH},}}=*")
_HOST = re.compile(r"(?:[a-zA-Z0-9._-]+|\[[0-9a-fA-F:.]+\])(?::(?:[0-9]{1,5}|\*))?")


def valid_http_host(value: str, *, wildcard_port: bool = False) -> bool:
    return bool(_HOST.fullmatch(value)) and (wildcard_port or "*" not in value)


def _secret(name: str, default: str = "", *, allow_empty: bool = False) -> str:
    value = os.environ.get(name)
    filename = os.environ.get(f"{name}_FILE")
    if filename is not None:
        if value is not None:
            raise ValueError(f"set only one of {name} and {name}_FILE")
        try:
            value = Path(filename).read_text(encoding="utf-8").rstrip("\r\n")
        except (OSError, ValueError):
            raise ValueError(f"could not read {name}_FILE") from None
        if not value.strip():
            raise ValueError(f"{name}_FILE must contain a value")
    if value is None:
        return default
    if not allow_empty and not value.strip():
        raise ValueError(f"{name} must contain a value")
    return value


def _pairs(spec: str, name: str) -> tuple[tuple[str, str], ...]:
    if not spec.strip():
        return ()
    pairs: list[tuple[str, str]] = []
    for index, entry in enumerate(spec.split(","), start=1):
        principal, sep, value = entry.partition("=")
        if not sep or not principal.strip() or not value.strip():
            raise ValueError(f"malformed entry {index} in {name}")
        pairs.append((principal.strip(), value.strip()))
    return tuple(pairs)


def _valid_credential(credential: str) -> bool:
    # Development historically accepts interior equals (e.g. abc=def).
    return bool(credential) and all(33 <= ord(ch) <= 126 and ch != "," for ch in credential)


def _validate_api_tokens(api_tokens: tuple[tuple[str, str], ...]) -> None:
    tokens = set()
    for principal, token in api_tokens:
        try:
            validate_http_principal(principal)
        except PrincipalError:
            raise ValueError("MEMORAMUM_API_TOKENS contains an invalid principal") from None
        if not isinstance(token, str) or not _valid_credential(token):
            raise ValueError("MEMORAMUM_API_TOKENS contains an invalid bearer token")
        if token in tokens:
            raise ValueError("MEMORAMUM_API_TOKENS contains a duplicate bearer token")
        tokens.add(token)


def parse_api_tokens(spec: str) -> tuple[tuple[str, str], ...]:
    """Parse a comma-separated list of `principal=token` entries (ADR-0014)."""
    pairs = _pairs(spec, "MEMORAMUM_API_TOKENS")
    _validate_api_tokens(pairs)
    return pairs


def _validate_delegations(delegations: frozenset[tuple[str, str]]) -> None:
    for actor, user in delegations:
        try:
            validate_http_principal(actor)
            validate_http_principal(user)
        except PrincipalError:
            raise ValueError("MEMORAMUM_DELEGATIONS contains an invalid principal") from None
        if not actor.startswith("agent:") or not user.startswith("user:"):
            raise ValueError("MEMORAMUM_DELEGATIONS requires 'agent:<id>=user:<id>' entries")
        if "*" in actor or "*" in user:
            raise ValueError("MEMORAMUM_DELEGATIONS requires exact principals")


def parse_delegations(spec: str) -> frozenset[tuple[str, str]]:
    """Parse a comma-separated list of exact `agent=user` delegation grants."""
    pairs = frozenset(_pairs(spec, "MEMORAMUM_DELEGATIONS"))
    _validate_delegations(pairs)
    return pairs


def resolve_bearer_actor(
    api_tokens: tuple[tuple[str, str], ...], authorization: str | None
) -> str | None:
    """The ADR-0014 resolver, shared by both facades (REST and the
    streamable-HTTP MCP endpoint, ADR-0015): the principal bound to the
    presented bearer credential. Returns None when no tokens are
    configured (the dev-mode shim); raises LookupError for a missing or
    unknown credential."""
    if not api_tokens:
        return None
    credential = ""
    if authorization:
        scheme, _, rest = authorization.partition(" ")
        if scheme.lower() == "bearer":
            credential = rest.strip(" \t")
    if not _valid_credential(credential):
        raise LookupError("valid bearer token required")
    actor = None
    for principal, token in api_tokens:      # constant-shape scan, no early exit
        if secrets.compare_digest(credential, token):
            actor = principal
    if actor is None:
        raise LookupError("valid bearer token required")
    return actor


@dataclass(frozen=True)
class Settings:
    database_url: str = field(
        default_factory=lambda: _secret("MEMORAMUM_DATABASE_URL", DEFAULT_DATABASE_URL),
        repr=False,
    )
    org_scope_id: str = field(
        default_factory=lambda: os.environ.get("MEMORAMUM_ORG_SCOPE", "org:acme")
    )
    # Embedding provider: 'openai' (model-backed), 'none' (lexical-only),
    # or 'hash' (deterministic development/test stand-in).
    embedder: str = field(default_factory=lambda: os.environ.get("MEMORAMUM_EMBEDDER", "none"))
    # Contradiction judge (doc 03 §3): 'exact' (duplicates only — write-time
    # contradiction detection off without a model), 'overlap'
    # (deterministic dev/test stand-in) or 'jev' (the System One judge,
    # ADR-0019 — needs TYPESAFE_API_KEY, checked at startup). All behind
    # the same interface (lifecycle.Judge).
    judge: str = field(default_factory=lambda: os.environ.get("MEMORAMUM_JUDGE", "exact"))
    # PII analyzer (doc 06 §4): 'structured' in production, 'regex' in
    # development. 'none' disables scanning in development.
    pii_analyzer: str | None = field(default_factory=lambda: os.environ.get("MEMORAMUM_PII"))
    # Background extraction (doc 07 §1): 'openai' enables model extraction.
    # 'marker' is the development default and 'none' the production default.
    extractor: str | None = field(default_factory=lambda: os.environ.get("MEMORAMUM_EXTRACTOR"))
    # Reflection (doc 07 §2): 'openai' enables model summarization, 'none'
    # disables it, and 'theme' clusters episodes in development.
    reflector: str = field(default_factory=lambda: os.environ.get("MEMORAMUM_REFLECTOR", "none"))

    # Extraction debounce (doc 07 §1): accumulate, run at conversation-lull,
    # never wait past the cap.
    extraction_debounce_minutes: int = 30
    extraction_cap_hours: int = 4

    # Reflection: minimum cluster of related episodic memories to distill.
    reflection_min_cluster: int = 3

    # Poisoning anomaly checks (doc 06 §3 detection, doc 07 §2 hygiene).
    anomaly_author_daily_writes: int = 30    # staged writes traced to one author per 24 h
    outlier_min_scope_size: int = 5          # embedding-outlier check needs a population
    # Cosine distance from the scope centroid that counts as an outlier.
    # Real embeddings cluster far tighter than this; the dev hash embedder
    # is near-orthogonal noise, so the default is deliberately high.
    outlier_distance: float = 0.9

    # Membership-sync staleness bound (doc 07 §5): beyond this many seconds
    # since a surface's last sync heartbeat, private-trust-class scopes on
    # that surface fail closed and other reads note the staleness in their
    # READ event. Only surfaces that heartbeat (membership_sync table) are
    # bounded — membership authored directly in the service can't go stale.
    membership_staleness_bound_seconds: int = 300

    # HTTP bearer tokens, each bound to one principal (ADR-0014).
    api_tokens: tuple[tuple[str, str], ...] = field(
        default_factory=lambda: parse_api_tokens(_secret("MEMORAMUM_API_TOKENS", allow_empty=True)),
        repr=False,
    )

    oidc_config_file: str | None = field(
        default_factory=lambda: os.environ.get("MEMORAMUM_OIDC_CONFIG_FILE")
    )

    # Remote MCP Host allowlist (ADR-0020), required in production.
    mcp_allowed_hosts: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            h.strip()
            for h in os.environ.get("MEMORAMUM_MCP_ALLOWED_HOSTS", "").split(",")
            if h.strip()
        )
    )

    # Erasure attestations (doc 06 §2.2 step 5) are HMAC-signed with this
    # key. Production requires a distinct deployment secret.
    attestation_key: str = field(
        default_factory=lambda: _secret("MEMORAMUM_ATTESTATION_KEY", DEFAULT_ATTESTATION_KEY),
        repr=False,
    )

    # Status-promotion rule, doc 03 §4 defaults (global; the doc's
    # "per-category tunable" remains future policy surface).
    promote_reobservations: int = 1
    promote_useful_retrievals: int = 2
    promote_floor_days: int = 3        # agent_observed from non-member authors
    promote_tenure_days: int | None = None  # unchallenged tenure, off by default

    # Storage-side sweeps, doc 03 §5 defaults.
    staged_idle_archive_days: int = 30       # staged, never retrieved, unreinforced
    contradiction_escalate_days: int = 7     # held contradiction → escalate to review
    contradiction_archive_days: int = 30     # held contradiction → archive challenger
    decay_archive_threshold: float = 0.05    # active, R below this → archive candidate
    decay_archive_grace_days: float = 7.0    # candidates archive on a later run (visibility first)
    history_retention_days: int = 365        # deprecated older than this → archive

    # Retrieval scoring knobs, doc 04 §3 defaults. The policy engine tunes
    # both halves of the read policy per agent: the gates (trust floor,
    # sensitivity ceiling, staged inclusion, category deny-lists — doc 05
    # §4.2) and the score-factor exponents (ADR-0018), which fall back to
    # `score_weights` below when no layer sets them.
    status_weights: dict = field(
        default_factory=lambda: {"invariant": 1.2, "active": 1.0, "staged": 0.6}
    )
    # Exponents on the five doc 04 §3 factors: 0 disables a factor, 1 is
    # the documented default, >1 sharpens it (ADR-0018).
    score_weights: dict = field(
        default_factory=lambda: {
            "relevance": 1.0, "retention": 1.0, "trust": 1.0,
            "status": 1.0, "scope_proximity": 1.0,
        }
    )
    # Base decay time constant in days per unit of strength (doc 03 §5 gives
    # the curve R = exp(-t/S) and the kind ratios; the base constant is an
    # implementation default).
    decay_base_days: float = 30.0
    # episodic decays ~4× faster than semantic; procedural ~4× slower.
    decay_kind_factor: dict = field(
        default_factory=lambda: {"semantic": 1.0, "episodic": 0.25, "procedural": 4.0, "profile": 1.0}
    )
    # Scope-proximity weight: position i in the chain scores proximity_base**i.
    scope_proximity_base: float = 0.9
    # Retrieval trust floor when no policy supplies one (doc 05 §4.2).
    default_trust_floor: float = 0.3

    # Per-leg admission gates (ADR-0016). These bound what counts as
    # relevant at all, so they are properties of the embedding space and of
    # the deployment — not per-agent weights.
    #
    # Cosine distance beyond which a vector neighbour is not a candidate.
    # Like `outlier_distance` above, the default is calibrated for the dev
    # hash embedder, whose vectors are near-orthogonal noise; a real model
    # embedder clusters far tighter and wants roughly 0.4–0.6.
    vector_distance_ceiling: float = 0.85
    # pg_trgm word similarity a query must reach against its best-matching
    # extent of a memory's content to enter the literal leg (ADR-0017).
    # Postgres' own default for `<%` is 0.6; long prose queries essentially
    # never clear it, which is what keeps the leg identifier-shaped.
    word_similarity_threshold: float = 0.6
    # HNSW search breadth for the vector leg. Retrieval always filters
    # (scope chain, status, trust floor) and HNSW filters after the index
    # walk, so the default ef_search of 40 can under-return on a selective
    # chain (doc 07 §3). Iterative scans are used on top where the pgvector
    # build offers them.
    hnsw_ef_search: int = 200
    # Hash-chain the event log for these scope families (doc 02 §5).
    hash_chain_families: frozenset = frozenset({"subject"})
    # Context-block budget is in tokens; we approximate tokens as chars/4.
    chars_per_token: int = 4

    environment: str = field(default_factory=lambda: os.environ.get("MEMORAMUM_ENV", "development"))
    delegations: frozenset[tuple[str, str]] = field(
        default_factory=lambda: parse_delegations(os.environ.get("MEMORAMUM_DELEGATIONS", ""))
    )

    def __post_init__(self) -> None:
        if self.environment not in ("development", "production"):
            raise ValueError("MEMORAMUM_ENV must be 'development' or 'production'")
        if self.pii_analyzer is None:
            object.__setattr__(self, "pii_analyzer", "structured" if self.is_production else "regex")
        if self.extractor is None:
            object.__setattr__(self, "extractor", "none" if self.is_production else "marker")
        _validate_api_tokens(self.api_tokens)
        _validate_delegations(self.delegations)
        if any(not valid_http_host(host, wildcard_port=True) for host in self.mcp_allowed_hosts):
            raise ValueError("MEMORAMUM_MCP_ALLOWED_HOSTS requires exact hosts with optional ports")
        if self.is_production:
            if not self.org_scope_id.strip():
                raise ValueError("production requires a nonempty organization scope")
            for value, forbidden, name in (
                (self.embedder, "hash", "MEMORAMUM_EMBEDDER"),
                (self.judge, "overlap", "MEMORAMUM_JUDGE"),
                (self.pii_analyzer, "none", "MEMORAMUM_PII"),
                (self.extractor, "marker", "MEMORAMUM_EXTRACTOR"),
                (self.reflector, "theme", "MEMORAMUM_REFLECTOR"),
            ):
                if value == forbidden:
                    raise ValueError(f"production does not allow {name}={forbidden}")
            if not self.database_url.strip() or self.database_url == DEFAULT_DATABASE_URL:
                raise ValueError("production requires an explicit MEMORAMUM_DATABASE_URL")
            try:
                conninfo_to_dict(self.database_url)
            except (ProgrammingError, ValueError):
                raise ValueError("invalid MEMORAMUM_DATABASE_URL") from None
            if not _PRODUCTION_SECRET.fullmatch(self.attestation_key):
                raise ValueError("production requires a MEMORAMUM_ATTESTATION_KEY of at least "
                                 "32 bearer-safe characters")
            for _, token in self.api_tokens:
                if not _PRODUCTION_SECRET.fullmatch(token):
                    raise ValueError("production requires API tokens of at least 32 bearer-safe characters")
                if token == self.attestation_key:
                    raise ValueError("the attestation key must be distinct from all API tokens")

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def has_http_credentials(self) -> bool:
        return bool(self.api_tokens or self.oidc_config_file is not None)

    @property
    def production_org(self) -> str | None:
        return self.org_scope_id if self.is_production else None

    def validate_http(self, *, mcp: bool = False) -> None:
        if self.oidc_config_file is not None:
            if self.api_tokens:
                raise ValueError("configure either MEMORAMUM_OIDC_CONFIG_FILE or MEMORAMUM_API_TOKENS")
            IdentityConfig.load(self.oidc_config_file)
        if self.is_production:
            if not self.has_http_credentials:
                raise ValueError("production HTTP requires MEMORAMUM_API_TOKENS or MEMORAMUM_OIDC_CONFIG_FILE")
            if mcp and any(not actor.startswith("agent:") for actor, _ in self.api_tokens):
                raise ValueError("production HTTP MCP accepts only agent principals")
            if mcp and not self.mcp_allowed_hosts:
                raise ValueError("production HTTP MCP requires MEMORAMUM_MCP_ALLOWED_HOSTS")


def settings_from_env() -> Settings:
    return Settings()
