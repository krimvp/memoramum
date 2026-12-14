"""The learning-policy engine: layered, default-deny, strictest-wins (doc 05).

P3 (doc 07 §6) makes this the full engine: policy documents ("YAML in,
canonical JSON out", doc 05 §5) parsed into layers — org > surface >
agent > user-preference — evaluated per write with first-match-wins
inside a layer and strictest-wins across layers (deny > ask > stage >
allow). Strategies are the allowlist: no match anywhere → deny. The
engine also owns routing (policy, not the agent, decides where a write
lands), the promotion gates of doc 05 §3, the read-side attribute rules
of doc 05 §4.2 (sensitivity ceilings, trust floors, category deny-lists),
per-category retention overrides, and simulation support (doc 05 §5).

It also owns its store and the fixed gates around the layers: loading
the layer stack from `policies` (failing writes closed when that read
fails, doc 07 §5), storing new document versions, the break-glass flag
in `agent_freezes`, the enrollment and PII-block overrides of a write
verdict, how a promotion's gate and write verdict combine, the
memory_forget gate, and who may answer an `ask`. The API core enacts
the verdicts and writes the events.

The org layer falls back to a built-in baseline when no org policy
document is stored: secrets denied at the floor, and every origin kind
carrying its doc 03 §2 entry semantics — `explicit_user_ask` allowed,
`llm_inferred` and `agent_observed` staged (ADR-0003), `consolidated`
allowed (the write path computes the weakest-input entry tier),
`imported` staged. Anything else stays default-deny.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

import psycopg

from . import scopes

VERDICTS = ("allow", "stage", "ask", "deny")
_STRICTNESS = {"deny": 3, "ask": 2, "stage": 1, "allow": 0}

LAYERS = ("org", "surface", "agent", "user_pref")
SENSITIVITIES = ("public", "internal", "confidential", "restricted")
_SENSITIVITY_RANK = {s: i for i, s in enumerate(SENSITIVITIES)}
ROUTES = ("source", "subject", "module", "agent")
CONFIRMERS = ("flow_user", "scope_member", "subject", "module_owner", "maintainer")

# The two halves of a `read:` section (doc 05 §4.2). The first four are
# *gates* — they decide what may be retrieved at all, and compose
# strictest-wins like every other axis. `weights` are the doc 04 §3 score
# exponents, which only reorder what the gates permitted and compose by
# narrowest-setter-wins under an org pin (ADR-0018).
_READ_GATES = ("include_staged", "trust_floor", "sensitivity_ceiling", "deny_categories")
_READ_KEYS = {*_READ_GATES, "weights"}
SCORE_WEIGHTS = ("relevance", "retention", "trust", "status", "scope_proximity")
MAX_SCORE_WEIGHT = 5.0


class PolicyError(ValueError):
    pass


def sensitivity_rank(sensitivity: str) -> int:
    if sensitivity not in _SENSITIVITY_RANK:
        raise PolicyError(f"unknown sensitivity {sensitivity!r}")
    return _SENSITIVITY_RANK[sensitivity]


def stricter(a: str, b: str) -> str:
    return a if _STRICTNESS[a] >= _STRICTNESS[b] else b


def parse_ttl(value) -> float | None:
    """'365d' / '12h' / int days → days."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([dh])", str(value).strip())
    if not m:
        raise PolicyError(f"unparseable ttl {value!r} (expected e.g. '90d' or '12h')")
    n = float(m.group(1))
    return n if m.group(2) == "d" else n / 24.0


@dataclass(frozen=True)
class Candidate:
    """The classified write (doc 05 §2's pipeline input): what strategy
    matching is structural over — kind / category / origin / scope-class
    set membership, plus subjects and flow context."""

    kind: str
    categories: tuple[str, ...] = ()
    origin_kind: str = "llm_inferred"
    subjects: tuple[str, ...] = ()
    participants: tuple[str, ...] = ()
    surface: str | None = None
    scope_class: str = "internal_public"   # trust_class of the scope written to


@dataclass(frozen=True)
class Strategy:
    """One row of the strategy allowlist (doc 05 §1). Empty tuple = match any."""

    name: str
    decision: str
    kinds: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    origin_kinds: tuple[str, ...] = ()
    subjects: str | None = None            # 'participants': only about people in the flow
    surfaces: tuple[str, ...] = ()         # user-pref tightening per surface (doc 05 §2)
    scope_classes: tuple[str, ...] = ()    # trust_class set membership (doc 05 §2)
    route_scope: str = "source"            # 'source' (default) | 'subject' (doc 05 §1)
    ttl_days: float | None = None
    sensitivity_floor: str | None = None
    reason: str = ""

    def matches(self, c: Candidate) -> bool:
        if self.kinds and c.kind not in self.kinds:
            return False
        if self.origin_kinds and c.origin_kind not in self.origin_kinds:
            return False
        if self.categories and not set(self.categories) & set(c.categories):
            return False
        if self.subjects == "participants" and (
            not c.subjects or not set(c.subjects) <= set(c.participants)
        ):
            return False
        if self.surfaces and c.surface not in self.surfaces:
            return False
        if self.scope_classes and c.scope_class not in self.scope_classes:
            return False
        return True


@dataclass(frozen=True)
class PolicyLayer:
    name: str                              # 'org' | 'surface' | 'agent' | 'user_pref'
    version: str
    applies_to: str | None = None
    strategies: tuple[Strategy, ...] = field(default_factory=tuple)
    procedural_writes: str | None = None   # 'ask' | 'deny': kind=procedural minimum verdict
    promotion: dict = field(default_factory=dict)
    retention: tuple[dict, ...] = field(default_factory=tuple)
    read: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Verdict:
    decision: str
    rule_id: str                           # winning '<layer>/<strategy>@<version>' id
    reason: str
    layer_verdicts: dict                   # per-layer rule id → decision, for the event
    route_scope: str = "source"            # from the winning strategy
    ttl_days: float | None = None
    sensitivity_floor: str | None = None   # max floor across matched strategies


BUILTIN_ORG_LAYER = PolicyLayer(
    name="org",
    version="builtin-1",
    strategies=(
        Strategy(
            name="secrets",
            decision="deny",
            categories=("credentials", "secrets"),
            reason="credentials and secrets are never memorized (org floor)",
        ),
        Strategy(
            name="explicit-asks",
            decision="allow",
            origin_kinds=("explicit_user_ask",),
            reason="the user said 'remember this' — skips staging (doc 03 §2)",
        ),
        Strategy(
            name="inferred-stage",
            decision="stage",
            origin_kinds=("llm_inferred",),
            reason="agent judgment mid-conversation: useful immediately, trusted later (doc 03 §2)",
        ),
        Strategy(
            name="observed-stage",
            decision="stage",
            origin_kinds=("agent_observed",),
            reason="background extraction over third-party messages is the main"
                   " poisoning surface — staged by default (doc 03 §2, ADR-0003)",
        ),
        Strategy(
            name="consolidated-procedural",
            decision="ask",
            kinds=("procedural",),
            origin_kinds=("consolidated",),
            reason="reflection-produced procedural candidates default to ask —"
                   " they steer behavior (doc 07 §2)",
        ),
        Strategy(
            name="consolidated",
            decision="allow",
            origin_kinds=("consolidated",),
            reason="consolidator output; the entry tier and trust inherit from"
                   " the weakest input (doc 03 §2, doc 06 §3)",
        ),
        Strategy(
            name="imported-stage",
            decision="stage",
            origin_kinds=("imported",),
            reason="bulk imports are unaudited by definition — staged by default (doc 03 §2)",
        ),
    ),
)


# The shipped default for the dev-time agent surface (ADR-0012/0013): used
# when flow.surface == 'ide' and no surface policy is stored, mirroring the
# BUILTIN_ORG_LAYER fallback. Codebase conventions route to the touched
# module scope (fallback project); personal task tactics stay in the writing
# agent's own scope. Both stage — reinforcement decides promotion (doc 03 §4).
BUILTIN_IDE_SURFACE_LAYER = PolicyLayer(
    name="surface",
    version="builtin-ide-1",
    applies_to="surface:ide",
    strategies=(
        Strategy(
            name="codebase-conventions",
            decision="stage",
            categories=("codebase_convention",),
            route_scope="module",
            reason="dev-time codebase conventions route to the touched module scope,"
                   " staged for reinforcement (ADR-0013)",
        ),
        Strategy(
            name="task-tactics",
            decision="stage",
            categories=("task_tactic",),
            route_scope="agent",
            reason="personal dev-time task tactics stay in the writing agent's"
                   " own scope (ADR-0013)",
        ),
    ),
)


# ---------- document parsing (doc 05 §1 shape; §5: YAML in, canonical JSON out) ----------

_STRATEGY_KEYS = {"name", "kinds", "categories", "origin_kinds", "subjects", "surfaces",
                  "scope_classes", "route", "decision", "ttl", "sensitivity_floor", "reason"}


def parse_document(document) -> dict:
    """Validate a policy document (dict, or a YAML string) and return its
    canonical JSON-shaped form. Raises PolicyError on anything malformed —
    policy is reviewable configuration, not best-effort input."""
    if isinstance(document, str):
        import yaml  # the YAML-in edge of doc 05 §5

        document = yaml.safe_load(document)
    if not isinstance(document, dict):
        raise PolicyError("a policy document must be a mapping")
    doc = dict(document)
    name = doc.get("policy")
    layer = doc.get("layer")
    applies_to = doc.get("applies_to")
    if not name or not isinstance(name, str):
        raise PolicyError("policy documents need a 'policy' name")
    if layer not in LAYERS:
        raise PolicyError(f"unknown layer {layer!r} (expected one of {LAYERS})")
    if not applies_to or not isinstance(applies_to, str):
        raise PolicyError("policy documents need 'applies_to'")

    canonical = {"policy": name, "layer": layer, "applies_to": applies_to}
    learning = doc.get("learning") or {}
    if learning.get("default", "deny") != "deny":
        raise PolicyError("learning.default can only be 'deny' (doc 05 §1: default deny)")
    strategies = []
    for raw in learning.get("strategies") or []:
        unknown = set(raw) - _STRATEGY_KEYS
        if unknown:
            raise PolicyError(f"unknown strategy keys {sorted(unknown)} in {raw.get('name')!r}")
        if raw.get("decision") not in VERDICTS:
            raise PolicyError(f"strategy {raw.get('name')!r} needs a decision in {VERDICTS}")
        route = raw.get("route") or {}
        if isinstance(route, str):
            route = {"scope": route}
        if route.get("scope", "source") not in ROUTES:
            raise PolicyError(f"unknown route {route!r} (expected scope: source|subject|module|agent)")
        if raw.get("subjects") not in (None, "participants"):
            raise PolicyError("strategy 'subjects' only supports 'participants'")
        floor = raw.get("sensitivity_floor")
        if floor is not None:
            sensitivity_rank(floor)
        parse_ttl(raw.get("ttl"))
        if not raw.get("name"):
            raise PolicyError("every strategy needs a name")
        strategies.append({k: raw[k] for k in _STRATEGY_KEYS if raw.get(k) is not None})
    procedural = learning.get("procedural_writes")
    if procedural not in (None, "ask", "deny"):
        raise PolicyError("procedural_writes can only tighten: 'ask' or 'deny'")
    canonical["learning"] = {"default": "deny", "strategies": strategies}
    if procedural:
        canonical["learning"]["procedural_writes"] = procedural

    promotion = doc.get("promotion") or {}
    for key, allowed in (("to_shared_scope", ("ask", "deny")),
                         ("to_subject_scope", ("ask", "deny")),
                         ("to_module_scope", ("ask", "deny")),
                         ("to_project_scope", ("ask", "deny")),
                         ("from_private_scope", ("deny",))):
        if key in promotion and promotion[key] not in allowed:
            raise PolicyError(f"promotion.{key} can only tighten the default: {allowed}")
    confirmers = promotion.get("confirmers", [])
    if not set(confirmers) <= {"scope_member", "subject", "module_owner", "maintainer"}:
        raise PolicyError(
            "promotion.confirmers supports 'scope_member', 'subject',"
            " 'module_owner' and 'maintainer'"
        )
    if promotion:
        canonical["promotion"] = promotion

    retention = (doc.get("retention") or {}).get("overrides") or []
    for o in retention:
        if not o.get("categories"):
            raise PolicyError("retention overrides match on categories")
        parse_ttl(o.get("ttl"))
        if o.get("expiry_mode", "archive") not in ("archive", "tombstone"):
            raise PolicyError("expiry_mode is 'archive' or 'tombstone'")
    if retention:
        canonical["retention"] = {"overrides": retention}

    read = doc.get("read") or {}
    if "sensitivity_ceiling" in read:
        sensitivity_rank(read["sensitivity_ceiling"])
    if not set(read) <= _READ_KEYS:
        raise PolicyError(f"unknown read-policy keys {sorted(set(read) - _READ_KEYS)}")
    for key, value in (read.get("weights") or {}).items():
        if key not in SCORE_WEIGHTS:
            raise PolicyError(
                f"unknown retrieval weight {key!r} (expected {sorted(SCORE_WEIGHTS)})"
            )
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise PolicyError(f"retrieval weight {key!r} must be a number")
        if not 0.0 <= float(value) <= MAX_SCORE_WEIGHT:
            raise PolicyError(
                f"retrieval weight {key!r} must be within [0, {MAX_SCORE_WEIGHT}]"
            )
    if read:
        canonical["read"] = read
    return canonical


def layer_from_document(doc: dict, version: int | str) -> PolicyLayer:
    strategies = tuple(
        Strategy(
            name=s["name"],
            decision=s["decision"],
            kinds=tuple(s.get("kinds") or ()),
            categories=tuple(s.get("categories") or ()),
            origin_kinds=tuple(s.get("origin_kinds") or ()),
            subjects=s.get("subjects"),
            surfaces=tuple(s.get("surfaces") or ()),
            scope_classes=tuple(s.get("scope_classes") or ()),
            route_scope=(s.get("route") or {}).get("scope", "source")
            if isinstance(s.get("route"), dict) else (s.get("route") or "source"),
            ttl_days=parse_ttl(s.get("ttl")),
            sensitivity_floor=s.get("sensitivity_floor"),
            reason=s.get("reason", ""),
        )
        for s in doc["learning"]["strategies"]
    )
    return PolicyLayer(
        name=doc["layer"],
        version=f"{doc['policy']}@v{version}",
        applies_to=doc["applies_to"],
        strategies=strategies,
        procedural_writes=doc["learning"].get("procedural_writes"),
        promotion=doc.get("promotion") or {},
        retention=tuple((doc.get("retention") or {}).get("overrides") or ()),
        read=doc.get("read") or {},
    )


# ---------- write evaluation (doc 05 §2) ----------

def evaluate(layers: list[PolicyLayer], candidate: Candidate) -> Verdict:
    """First match wins within a layer; layers combine strictest-wins
    (deny > ask > stage > allow). No match anywhere → deny (default deny).
    A layer that matches nothing contributes nothing — the per-document
    `default: deny` is the global default restated, not a per-layer veto.

    Routing is its own axis (doc 05 §1: "route decouples what the agent
    asked from where it lands", and the §6 worked row where an
    `explicit-asks` allow still routes to the subject scope): the first
    *matching* strategy with a non-source route supplies the route (and
    its TTL, when the deciding strategy has none), even when a different
    strategy supplied the decision. Sensitivity floors aggregate to the
    strongest across matched strategies."""
    winning: Verdict | None = None
    layer_verdicts: dict = {}
    floors: list[str] = []
    ttls: list[float] = []
    route_scope = "source"
    for layer in layers:
        deciding = None
        for strategy in layer.strategies:
            if not strategy.matches(candidate):
                continue
            if deciding is None:
                deciding = strategy
            if strategy.sensitivity_floor:
                floors.append(strategy.sensitivity_floor)
            if strategy.route_scope != "source":
                if route_scope == "source":
                    route_scope = strategy.route_scope
                if strategy.ttl_days is not None:
                    ttls.append(strategy.ttl_days)
        if deciding is None:
            continue
        if deciding.ttl_days is not None:
            ttls.append(deciding.ttl_days)  # a shorter TTL is a tightening
        decision = deciding.decision
        rule_id = f"{layer.name}/{deciding.name}@{layer.version}"
        reason = deciding.reason
        if layer.procedural_writes and candidate.kind == "procedural":
            tightened = stricter(decision, layer.procedural_writes)
            if tightened != decision:
                decision = tightened
                rule_id = f"{layer.name}/procedural-writes@{layer.version}"
                reason = "kind=procedural always asks (it steers behavior, doc 05 §1)"
        layer_verdicts[rule_id] = decision
        if winning is None or _STRICTNESS[decision] > _STRICTNESS[winning.decision]:
            winning = Verdict(decision, rule_id, reason, {})
    if winning is None:
        winning = Verdict(
            "deny", "default-deny", "no learning policy matched this write (default deny)", {}
        )
        layer_verdicts["default-deny"] = "deny"
    floor = max(floors, key=sensitivity_rank) if floors else None
    return Verdict(winning.decision, winning.rule_id, winning.reason, layer_verdicts,
                   route_scope=route_scope, ttl_days=min(ttls) if ttls else None,
                   sensitivity_floor=floor)


# ---------- promotion gates (doc 05 §3) ----------

@dataclass(frozen=True)
class PromotionGate:
    decision: str
    rule_id: str
    reason: str
    confirmer: str | None = None       # who may confirm an 'ask'


def promotion_gate(
    layers: list[PolicyLayer], *, crossing: str, source_trust_class: str,
) -> PromotionGate:
    """The doc 05 §3 defaults, tightened (never loosened) by the layers'
    `promotion:` sections. `crossing` is 'narrowing' (target is a descendant
    of the source), 'subject' (target is a subject scope), 'module' (target
    is a module scope: mr/dev-session → module, ADR-0011), 'module_project'
    (source is a module scope, target its ancestor project, ADR-0011) or
    'shared' (any other move — up the tree or sideways)."""
    if source_trust_class == "private":
        return PromotionGate(
            "deny", "org/promotion-private-floor",
            "nothing leaves a private scope automatically (org floor, doc 05 §3)",
        )
    if source_trust_class == "shared_external":
        return PromotionGate(
            "deny", "org/promotion-shared-external",
            "promotions out of shared_external scopes are denied by default (doc 05 §3)",
        )
    if crossing == "narrowing":
        return PromotionGate(
            "allow", "org/promotion-narrowing",
            "broader → narrower needs no ceremony (doc 01 §3.2)",
        )
    key = {"subject": "to_subject_scope", "module": "to_module_scope",
           "module_project": "to_project_scope"}.get(crossing, "to_shared_scope")
    decision, rule_id = "ask", f"org/promotion-{crossing}-default"
    reason = {
        "subject": "container → subject crossings ask the subject (doc 05 §3)",
        "module": "mr → module crossings ask the module owner (ADR-0011)",
        "module_project": "module → project crossings ask a repo maintainer (ADR-0011)",
    }.get(crossing, "crossing into a shared scope asks a member of the source scope (doc 05 §3)")
    for layer in layers:
        tightened = stricter(decision, layer.promotion.get(key, decision))
        if tightened != decision:
            decision, rule_id = tightened, f"{layer.name}/promotion-{key}@{layer.version}"
            reason = f"promotion.{key} tightened to {tightened} by the {layer.name} layer"
    confirmer = {"subject": "subject", "module": "module_owner",
                 "module_project": "maintainer"}.get(crossing, "scope_member")
    return PromotionGate(decision, rule_id, reason, confirmer if decision == "ask" else None)


# ---------- read policy (doc 05 §1 `read:`, §4.2 attribute rules) ----------

@dataclass(frozen=True)
class ReadPolicy:
    include_staged: bool = True
    trust_floor: float | None = None            # None → the settings default
    sensitivity_ceiling: str = "restricted"     # no ceiling
    deny_categories: tuple[str, ...] = ()
    # doc 04 §3 score exponents; only the keys some layer set — the rest
    # fall through to the deployment defaults (Settings.score_weights).
    weights: tuple[tuple[str, float], ...] = ()

    def weight_map(self) -> dict[str, float]:
        return dict(self.weights)

    def candidate_filter(self, default_trust_floor: float) -> tuple[str, list]:
        """The gates as one SQL predicate over `memories m` with its
        parameters. Retrieval puts it inside its candidate query, so the
        gates filter candidates instead of post-filtering an over-fetched
        set (doc 04 §3), without retrieval knowing which gates there are.
        `include_staged` is not in it: it narrows the status set retrieval
        owns, and as-of reads do not apply it."""
        floor = default_trust_floor if self.trust_floor is None else self.trust_floor
        where, params = ["m.trust_score >= %s"], [floor]
        if self.sensitivity_ceiling != "restricted":
            where.append("m.sensitivity = ANY(%s)")
            params.append(list(SENSITIVITIES[: sensitivity_rank(self.sensitivity_ceiling) + 1]))
        if self.deny_categories:
            where.append("NOT (m.categories && %s)")
            params.append(list(self.deny_categories))
        return " AND ".join(where), params


# Internal system comparisons judge neighbors at any trust level.
# User and agent writes also apply the caller's read and write gates. Named so no caller reaches
# an ungated read by omission.
CONTRADICTION_NEIGHBORS = ReadPolicy(trust_floor=0.0).candidate_filter(0.0)


def read_policy(layers: list[PolicyLayer]) -> ReadPolicy:
    """Merge the layers' `read:` sections (doc 05 §4.2).

    The four *gates* compose strictest-wins: staged excluded if any layer
    excludes it, the highest trust floor, the lowest sensitivity ceiling,
    the union of category deny-lists.

    The `weights` compose differently, because "strictest" is undefined for
    a tuning exponent that cannot widen a read (ADR-0018): the org layer's
    weights are final, and below org the narrowest layer that sets a weight
    wins — layers arrive broadest-first, so a later setter simply overwrites
    an earlier one unless org already pinned that key.
    """
    include_staged = True
    floor: float | None = None
    ceiling = "restricted"
    deny: list[str] = []
    weights: dict[str, float] = {}
    org_pinned: set[str] = set()
    for layer in layers:
        r = layer.read
        if r.get("include_staged") is False:
            include_staged = False
        if r.get("trust_floor") is not None:
            floor = r["trust_floor"] if floor is None else max(floor, r["trust_floor"])
        if r.get("sensitivity_ceiling") is not None:
            if sensitivity_rank(r["sensitivity_ceiling"]) < sensitivity_rank(ceiling):
                ceiling = r["sensitivity_ceiling"]
        deny += [c for c in r.get("deny_categories", ()) if c not in deny]
        for key, value in (r.get("weights") or {}).items():
            if key in org_pinned:
                continue
            weights[key] = float(value)
            if layer.name == "org":
                org_pinned.add(key)
    return ReadPolicy(include_staged, floor, ceiling, tuple(deny),
                      tuple(sorted(weights.items())))


# ---------- retention overrides (doc 05 §1 `retention:`) ----------

def retention_override(layers: list[PolicyLayer], categories: list[str]) -> dict | None:
    """The strictest per-category override: the shortest TTL, and
    tombstone beats archive (doc 03 §5: categories that demand hard
    deletion at expiry)."""
    ttl: float | None = None
    mode = "archive"
    matched = False
    for layer in layers:
        for override in layer.retention:
            if not set(override["categories"]) & set(categories):
                continue
            matched = True
            o_ttl = parse_ttl(override.get("ttl"))
            if o_ttl is not None and (ttl is None or o_ttl < ttl):
                ttl = o_ttl
            if override.get("expiry_mode") == "tombstone":
                mode = "tombstone"
    return {"ttl_days": ttl, "expiry_mode": mode} if matched else None


def expiry_mode(cur, *, org_scope_id: str, memory: dict) -> str:
    """What reaching `expires_at` does to a stored memory (doc 03 §5):
    'tombstone' where a retention override on its categories demands hard
    deletion, else 'archive'. Judged under the layers of the agent that
    wrote it, on its scope's surface. `memory` carries the row plus its
    `responsible_agent` and `surface`."""
    layers = load_layers(
        cur, org_scope_id=org_scope_id,
        agent=memory["responsible_agent"] or "system:consolidator",
        surface=memory["surface"], subjects=memory["subject_ids"],
    )
    override = retention_override(layers, list(memory["categories"]))
    return "tombstone" if override and override["expiry_mode"] == "tombstone" else "archive"


# ---------- the policy store (doc 05 §5, doc 07 §5) ----------
#
# The engine reads its own tables: `policies` (versioned documents) and
# `agent_freezes` (break-glass). The API core writes the events around
# them; no other module touches these tables.

class PolicyUnavailable(Exception):
    """Doc 07 §5: the policy engine is unreachable. Writes fail closed —
    the caller queues and retries; nothing is stored without a verdict."""


def load_layers(
    cur, *, org_scope_id: str, agent: str, surface: str | None,
    subjects: list[str] | tuple = (), override: tuple | None = None,
    additional_surface: str | None = None,
) -> list[PolicyLayer]:
    """The layer stack for one evaluation: org → surface → agent →
    user-preference (one per user subject — users tighten what is
    learned *about them*, doc 05 §2). Latest stored version wins;
    the org layer falls back to the built-in baseline. `override`
    swaps one (layer, applies_to) slot for simulation mode."""
    specs = [("org", org_scope_id)]
    if surface:
        specs.append(("surface", f"surface:{surface}"))
    if additional_surface and additional_surface != surface:
        specs.append(("surface", f"surface:{additional_surface}"))
    specs.append(("agent", agent))
    for s in subjects or ():
        if s.startswith("user:"):
            specs.append(("user_pref", s))
    layers: list[PolicyLayer] = []
    for layer_name, applies_to in specs:
        if override and (layer_name, applies_to) == override[:2]:
            layers.append(override[2])
            continue
        row = cur.execute(
            "SELECT document, version FROM policies WHERE layer=%s AND applies_to=%s"
            " ORDER BY version DESC LIMIT 1",
            (layer_name, applies_to),
        ).fetchone()
        if row is not None:
            layers.append(layer_from_document(row["document"], row["version"]))
        elif layer_name == "org":
            layers.append(BUILTIN_ORG_LAYER)
        elif layer_name == "surface" and applies_to == "surface:ide":
            # The dev-time agent surface ships a built-in default when no
            # surface policy is stored (ADR-0012/0013), like the org layer.
            layers.append(BUILTIN_IDE_SURFACE_LAYER)
    return layers


def load_layers_for_write(cur, **kw) -> list[PolicyLayer]:
    """Doc 07 §5: policy engine unreachable → fail closed for writes.
    No layer stack, no verdict, nothing stored."""
    try:
        return load_layers(cur, **kw)
    except psycopg.Error as e:
        raise PolicyUnavailable(
            f"policy layers unreadable ({e}); write refused — queue and retry (doc 07 §5)"
        ) from e


def load_read_policy(cur, *, org_scope_id: str, agent: str,
                     surface: str | None,
                     additional_surface: str | None = None) -> tuple[ReadPolicy, bool]:
    """The merged read-side rules for this agent/surface, and whether the
    engine was unreachable — then the built-in org baseline stands in and
    the caller fails closed beyond the agent's own scope (doc 07 §5)."""
    try:
        # A statement error aborts its transaction. Roll back the policy
        # query before trying the fail-closed read on the same connection.
        with cur.connection.transaction():
            layers = load_layers(cur, org_scope_id=org_scope_id, agent=agent,
                                 surface=surface, additional_surface=additional_surface)
        return read_policy(layers), False
    except psycopg.Error:
        return read_policy([BUILTIN_ORG_LAYER]), True


def store_document(cur, parsed: dict, *, created_by: str) -> dict:
    """Store `parsed` as the next version of its (layer, applies_to) slot.
    Returns the new version, the previous one, and the strategy-level diff
    the POLICY_CHANGE event carries."""
    # Serialize version allocation even for the first document in a slot,
    # where there is no previous row to lock.
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                ("policy/" + parsed["layer"], parsed["applies_to"]))
    prev = cur.execute(
        "SELECT version, document FROM policies WHERE layer=%s AND applies_to=%s"
        " ORDER BY version DESC LIMIT 1",
        (parsed["layer"], parsed["applies_to"]),
    ).fetchone()
    version = (prev["version"] + 1) if prev else 1
    cur.execute(
        "INSERT INTO policies (name, layer, applies_to, version, document, created_by)"
        " VALUES (%s,%s,%s,%s,%s,%s)",
        (parsed["policy"], parsed["layer"], parsed["applies_to"], version,
         json.dumps(parsed), created_by),
    )
    old_names = {s["name"] for s in (prev["document"]["learning"]["strategies"] if prev else [])}
    new_names = {s["name"] for s in parsed["learning"]["strategies"]}
    return {"version": version, "previous_version": prev["version"] if prev else None,
            "diff": {"strategies_added": sorted(new_names - old_names),
                     "strategies_removed": sorted(old_names - new_names)}}


def active_documents(cur) -> list[dict]:
    """The latest version of every stored policy document."""
    return cur.execute(
        "SELECT DISTINCT ON (layer, applies_to) name, layer, applies_to, version,"
        " document, created_by, created_at FROM policies"
        " ORDER BY layer, applies_to, version DESC",
    ).fetchall()


def simulate(cur, parsed: dict, *, org_scope_id: str, days: int) -> dict:
    """Simulation mode (doc 05 §5): evaluate a proposed policy against
    the last N days of POLICY_DECISION events and report what would
    change. Write decisions only — promotion gates and enrollment/PII
    denials are replayed as-is."""
    proposed = layer_from_document(parsed, "proposed")
    override = (parsed["layer"], parsed["applies_to"], proposed)
    rows = cur.execute(
        "SELECT event_id, at, actor, details FROM memory_events"
        " WHERE action='POLICY_DECISION' AND at >= now() - make_interval(days => %s)"
        " AND details ? 'origin_kind' AND NOT (details ? 'promotion')"
        " ORDER BY at",
        (days,),
    ).fetchall()
    evaluated, changed = 0, []
    for r in rows:
        d = r["details"]
        rule = d.get("rule_id", "")
        if rule.startswith(("access/", "pii/")):
            continue  # not a learning-policy outcome
        evaluated += 1
        layers = load_layers(cur, org_scope_id=org_scope_id, agent=r["actor"],
                             surface=d.get("surface"), subjects=d.get("subjects") or [],
                             override=override)
        new = evaluate(layers, Candidate(
            kind=d["kind"], categories=tuple(d.get("categories") or ()),
            origin_kind=d["origin_kind"],
            subjects=tuple(d.get("subjects") or ()),
            participants=tuple(d.get("participants") or ()),
            surface=d.get("surface"), scope_class=d.get("scope_class", "internal_public"),
        ))
        if new.decision != d.get("verdict"):
            changed.append({"event_id": str(r["event_id"]), "at": r["at"].isoformat(),
                            "actor": r["actor"], "old": d.get("verdict"),
                            "new": new.decision, "old_rule": rule,
                            "new_rule": new.rule_id})
    summary: dict[str, int] = {}
    for c in changed:
        key = f"{c['old']}->{c['new']}"
        summary[key] = summary.get(key, 0) + 1
    return {"policy": parsed["policy"], "layer": parsed["layer"],
            "applies_to": parsed["applies_to"], "window_days": days,
            "evaluated": evaluated, "changed": changed, "summary": summary}


def frozen(cur, actor: str) -> bool:
    """Break-glass (doc 05 §5): is this agent write-frozen?"""
    cur.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 0))",
                (f"agent_freeze:{actor}",))
    return _freeze_exists(cur, actor)


def _freeze_exists(cur, actor: str) -> bool:
    return cur.execute(
        "SELECT 1 FROM agent_freezes WHERE agent=%s AND released_at IS NULL LIMIT 1",
        (actor,),
    ).fetchone() is not None


def set_freeze(cur, agent: str, *, frozen_: bool, by: str, reason: str) -> None:
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"agent_freeze:{agent}",))
    if frozen_ and not _freeze_exists(cur, agent):
        cur.execute(
            "INSERT INTO agent_freezes (agent, frozen_by, reason) VALUES (%s,%s,%s)",
            (agent, by, reason),
        )
    elif not frozen_:
        cur.execute(
            "UPDATE agent_freezes SET released_at=now(), released_by=%s"
            " WHERE agent=%s AND released_at IS NULL",
            (by, agent),
        )


# ---------- the fixed gates around the layers (doc 04 §1, doc 05 §3, §5) ----------

def gate_write(verdict: Verdict, *, actor: str, target_scope: str, frozen_: bool,
               writable: bool, pii_block_reason: str | None) -> Verdict:
    """The layers' verdict, then the gates no document can loosen:
    break-glass (a frozen agent writes nothing), enrollment on the routed
    target (an agent not enrolled as writer never gets an 'allow', and this
    one replaces even a layer deny), and the PII pipeline's block."""
    if verdict.decision != "deny" and frozen_:
        verdict = Verdict("deny", "org/break-glass",
                          f"{actor} is write-frozen (break-glass, doc 05 §5)",
                          verdict.layer_verdicts)
    if not writable:
        verdict = Verdict("deny", "access/enrollment",
                          f"{actor} is not enrolled as a writer in {target_scope}",
                          verdict.layer_verdicts)
    if pii_block_reason is not None and verdict.decision != "deny":
        verdict = Verdict("deny", "pii/block", pii_block_reason, verdict.layer_verdicts)
    return verdict


def crossing(cur, source: dict, target: dict) -> str:
    """Classify a promotion for the doc 05 §3 gate table."""
    if target["family"] == "subject":
        return "subject"
    if target["family"] == "module":
        return "module"  # mr / dev-session → module (ADR-0011)
    if source["family"] == "module" and any(
        s["id"] == target["id"] for s in scopes.ancestors(cur, source["id"])
    ):
        return "module_project"  # module → its ancestor project (ADR-0011)
    if any(s["id"] == source["id"] for s in scopes.ancestors(cur, target["id"])):
        return "narrowing"  # broader → narrower: the target sits under the source
    return "shared"


def promotion_verdict(gate: PromotionGate, write_verdict: Verdict, *, actor: str,
                      target_scope: str, writable: bool,
                      frozen_: bool) -> tuple[str, str, str]:
    """A promotion is the stricter of the doc 05 §3 gate and the
    write-into-destination verdict. A 'stage' there means the content is
    learnable at the target; promotion never re-stages, so it maps to
    allow. Then enrollment on the target (the one tool where the agent
    names a scope, doc 04 §1) and break-glass. Returns (decision, rule_id,
    reason)."""
    write_decision = {"stage": "allow"}.get(write_verdict.decision, write_verdict.decision)
    if stricter(gate.decision, write_decision) == gate.decision:
        decision, rule_id, reason = gate.decision, gate.rule_id, gate.reason
    else:
        decision, rule_id, reason = write_decision, write_verdict.rule_id, write_verdict.reason
    if not writable:
        decision, rule_id = "deny", "access/enrollment"
        reason = f"{actor} is not enrolled as a writer in {target_scope}"
    if decision != "deny" and frozen_:
        decision, rule_id = "deny", "org/break-glass"
        reason = f"{actor} is write-frozen (break-glass, doc 05 §5)"
    return decision, rule_id, reason


def forget_verdict(*, actor: str, agent_frozen: bool, user: str | None,
                   invariant_unprivileged: bool, own_scope: bool,
                   authored_staged: bool) -> tuple[str, str, str]:
    """The memory_forget gate (doc 04 §1, doc 03 §6 path 1): an agent alone
    may forget only in its own `agent:*` scope, or what it authored that is
    still staged; a user forget is allowed except on an invariant without
    audit privilege; anything else asks a scope member. A frozen agent
    forgets nothing. Returns (decision, rule_id, reason); the caller has
    already refused a user who may not forget the memory at all."""
    if agent_frozen:
        return "deny", "org/break-glass", f"{actor} is write-frozen (break-glass, doc 05 §5)"
    if user is not None:
        if invariant_unprivileged:
            return ("ask", "forget/invariant",
                    "invariants change only by explicit privileged action (doc 03 §1)")
        return "allow", "forget/user", "user forget (doc 03 §6 path 1)"
    if own_scope or authored_staged:
        return ("allow", "forget/own-authority",
                "the agent's own notebook" if own_scope
                else "authored by the agent and still staged (doc 04 §1)")
    return ("ask", "forget/ask-default",
            "forgetting beyond the caller's own authority asks a scope member (doc 04 §1)")


def confirmer_refusal(cur, human: str, pending: dict) -> str | None:
    """Who may answer an `ask` (doc 05 §3): the user it was relayed to
    (writes), any member of the source scope (shared-scope promotions),
    the module owner or maintainer (ADR-0011), or the subject
    (subject-scope promotions). None when `human` may; else the reason."""
    kind = pending["confirmer"]
    if kind == "flow_user":
        expected = pending["on_behalf_of"]
        if expected is None:
            kind = "scope_member"  # agent-only flow: a scope member decides
        elif human == expected:
            return None
        else:
            return f"the ask was relayed to {expected}; {human} may not answer it"
    if kind == "scope_member":
        scope = pending["source_scope_id"] or pending["target_scope_id"]
        if scopes.user_can_see(cur, human, scope):
            return None
        return f"confirmers are members of {scope} (doc 05 §3); {human} is not"
    if kind in ("module_owner", "maintainer"):
        # mr → module asks the module_owner tuple on the module scope;
        # module → project asks the maintainer tuple on the project scope
        # (ADR-0011). Both are the target scope of the pending promotion.
        target = pending["target_scope_id"]
        if scopes._has_relation(cur, [target], kind, human):
            return None
        return f"only a {kind} of {target} confirms this crossing (ADR-0011); {human} is not"
    # subject: dana confirms what is recorded about dana in shared view.
    target = pending["target_scope_id"]
    owner = cur.execute(
        "SELECT principal FROM scope_relations WHERE scope_id=%s AND relation='owner'",
        (target,),
    ).fetchall()
    owners = {r["principal"] for r in owner} or {target.removeprefix("subject:").replace("/", ":", 1)}
    if human not in owners:
        return f"only the subject confirms crossings into {target} (doc 05 §3)"
    return None
