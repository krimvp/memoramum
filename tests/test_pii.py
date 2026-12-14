"""The PII pipeline (doc 06 §4): credentials block, contact details
redact, person mentions tokenize with stable per-scope pseudonyms, and
scope promotion re-runs the pipeline against the destination."""

from conftest import ADMIN, DANA, DEPLOYS_FLOW, SAGE_FOR_DANA, SYSTEM

from memoramum import pii
from memoramum.principals import Flow


def test_analyzer_finds_the_entity_kinds():
    found = pii.RegexAnalyzer().analyze(
        "ping @zara at zara@example.com or +31 20 555 0100; the api key is AKIAABCDEFGHIJKLMNOP"
    )
    kinds = {e.kind for e in found}
    assert kinds == {"person", "email", "phone", "credential"}


def test_credentials_block_the_write_even_uncategorized(svc):
    """The agent supplied no category; the classify step adds
    'credentials' and the org secrets floor denies (doc 05 §1: 'also
    enforced by the PII pipeline')."""
    out = svc.remember(
        SAGE_FOR_DANA, DEPLOYS_FLOW,
        content="the grafana password is s3cr3t-h4sh",
        kind="semantic", origin_kind="explicit_user_ask",
    )
    assert out["decision"] == "deny"
    assert "org floor" in out["reason"]


def test_contact_details_redact_before_store_and_embed(svc):
    out = svc.remember(
        SAGE_FOR_DANA, DEPLOYS_FLOW,
        content="Escalations for deploy incidents go to oncall-atlas@example.com",
        kind="semantic", origin_kind="explicit_user_ask", categories=["process"],
    )
    mem = svc.get_memory(SAGE_FOR_DANA, out["memory_id"])
    assert mem["content"] == "Escalations for deploy incidents go to [EMAIL]"
    prov = svc.status(ADMIN, memory_id=out["memory_id"])["provenance"]
    assert prov is not None  # actions recorded in provenance activity


def test_person_mentions_tokenize_stably_when_not_visible(svc):
    """@quinn is not a member anywhere near #deploys → tokenized, with the
    same pseudonym on every write into the scope (doc 06 §4)."""
    first = svc.remember(
        SAGE_FOR_DANA, DEPLOYS_FLOW,
        content="@quinn approves deploy exceptions",
        kind="semantic", origin_kind="explicit_user_ask", categories=["process"],
    )
    second = svc.remember(
        SAGE_FOR_DANA, DEPLOYS_FLOW,
        content="@quinn rotates the deploy captain schedule",
        kind="semantic", origin_kind="explicit_user_ask", categories=["process"],
    )
    m1 = svc.get_memory(SAGE_FOR_DANA, first["memory_id"])["content"]
    m2 = svc.get_memory(SAGE_FOR_DANA, second["memory_id"])["content"]
    assert m1 == "<PERSON_1> approves deploy exceptions"
    assert m2.startswith("<PERSON_1> ")


def test_members_are_not_tokenized(svc):
    out = svc.remember(
        SAGE_FOR_DANA, DEPLOYS_FLOW,
        content="@dana signs off on hotfix deploys",
        kind="semantic", origin_kind="explicit_user_ask", categories=["process"],
    )
    mem = svc.get_memory(SAGE_FOR_DANA, out["memory_id"])
    assert mem["content"] == "@dana signs off on hotfix deploys"


def test_promotion_reruns_the_pipeline_against_the_destination(svc):
    """zara is a #deploys member but not visible at workspace level: the
    promoted form is tokenized — a successor derived from the original,
    because content is immutable (ADR-0001)."""
    svc.set_relation(SYSTEM, "channel/C0DEP", "member", "user:zara")
    original = svc.remember(
        SAGE_FOR_DANA, DEPLOYS_FLOW,
        content="@zara owns the deploy calendar",
        kind="semantic", origin_kind="explicit_user_ask", categories=["process"],
    )["memory_id"]
    assert svc.get_memory(SAGE_FOR_DANA, original)["content"].startswith("@zara")

    out = svc.promote(SAGE_FOR_DANA, DEPLOYS_FLOW, memory_id=original,
                      target_scope="workspace/T024B")
    confirmed = svc.confirm_pending(DANA, out["pending_id"], approved=True)
    assert confirmed["transformed"] is True
    promoted = svc.get_memory(SAGE_FOR_DANA, confirmed["memory_id"])
    assert promoted["id"] != original
    assert promoted["scope_id"] == "workspace/T024B"
    assert promoted["content"].endswith("owns the deploy calendar")
    assert promoted["content"].startswith("<PERSON_")
    # The original stays channel-scoped; the promoted form derives from it.
    assert svc.get_memory(SAGE_FOR_DANA, original)["scope_id"] == "channel/C0DEP"
    status = svc.status(ADMIN, memory_id=confirmed["memory_id"])
    assert {"source_type": "memory", "source_id": original} in status["sources"]


def test_a_token_is_never_reissued_after_an_erasure(svc):
    """Erasure drops a person's detokenization (doc 06 §2.2). Surviving
    memories still carry that person's pseudonym, so a later person in the
    scope must get a new one: reusing it would name the wrong person, and
    reissuing a live one would collide."""
    channel = "channel/C0TOK"
    svc.create_scope(SYSTEM, scope_id=channel, family="container",
                     parent_scope_id="workspace/T024B", surface="slack")
    svc.set_relation(SYSTEM, channel, "member", "user:dana")
    svc.set_relation(SYSTEM, channel, "writer_agent", "agent:sage")
    svc.set_relation(SYSTEM, channel, "reader_agent", "agent:sage")
    flow = Flow(surface="slack", container=channel,
                participants=("user:dana",), session_id="s-tok")

    def token_for(person: str) -> str:
        out = svc.remember(
            SAGE_FOR_DANA, flow,
            content=f"@{person} reviews the canary dashboards",
            kind="semantic", origin_kind="explicit_user_ask", categories=["process"],
        )
        return svc.get_memory(SAGE_FOR_DANA, out["memory_id"])["content"].split()[0]

    issued = {token_for("tok-alpha"), token_for("tok-bravo")}
    assert len(issued) == 2

    svc.request_erasure(ADMIN, subject="user:tok-bravo")
    after_last = token_for("tok-charlie")
    assert after_last not in issued
    issued.add(after_last)

    svc.request_erasure(ADMIN, subject="user:tok-alpha")
    after_first = token_for("tok-delta")
    assert after_first not in issued
    assert token_for("tok-charlie") == after_last


def test_structured_analyzer_nl_es_scope_and_false_positives():
    analyzer = pii.make_analyzer("structured")
    samples = {
        "Het BSN is niet nodig; BSN: 123.456.782": ("gov_id", "123.456.782"),
        "DNI: 12345678-Z": ("gov_id", "12345678-Z"),
        "NIE X1234567L": ("gov_id", "X1234567L"),
        "Referencia personal 12345678Z": ("gov_id", "12345678Z"),
        "Bel 020-5550100": ("phone", "020-5550100"),
        "Llama al 612 345 678": ("phone", "612 345 678"),
        "Wachtwoord: voorbeeld": ("credential", "voorbeeld"),
        "contraseña = ejemplo": ("credential", "ejemplo"),
    }
    for source, expected in samples.items():
        assert [(entity.kind, entity.value) for entity in analyzer.analyze(source)] == [expected]
        assert pii.screen_raw_content(analyzer, source) is None
    ordinary = "Versie 12345678Q voor deploy ticket 123456782"
    assert analyzer.analyze(ordinary) == []
    assert pii.screen_raw_content(analyzer, ordinary) == ordinary
    assert pii.make_analyzer("structured", ("nl",)).analyze("DNI: 12345678-Z") == []
