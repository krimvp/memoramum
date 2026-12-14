"""Audit envelopes retain delivery and decision metadata without free text."""

from dataclasses import replace
from uuid import uuid4

from conftest import ADMIN, DEPLOYS_FLOW, SAGE_FOR_DANA

from memoramum import events


def test_recall_and_reinforcement_only_audit_envelope_metadata(svc):
    flow = replace(DEPLOYS_FLOW, session_id="audit-privacy-session")
    phrase = "Quarterly telemetry workshops use a whiteboard"
    secret = "PRIVATE_PAYLOAD_SENTINEL"
    mid = svc.remember(
        SAGE_FOR_DANA, flow, content=phrase, kind="semantic",
        origin_kind="explicit_user_ask", categories=["process"], justification=secret,
    )["memory_id"]

    query = f"{phrase} {secret}"
    assert mid in {hit["id"] for hit in svc.recall(SAGE_FOR_DANA, flow, query=query)}
    block = svc.context_block(SAGE_FOR_DANA, flow, focus=query, token_budget=1200)
    assert mid in block["memory_ids"]
    svc.reinforce(SAGE_FOR_DANA, flow, memory_id=mid, signal="useful", note=secret)

    reads = {
        event["details"]["path"]: event["details"]
        for event in svc.audit_events(ADMIN, action="READ")
        if event["details"]["session"] == flow.session_id
    }
    assert set(reads) == {"deliberate", "ambient"}
    assert all(mid in details["memory_ids"] for details in reads.values())
    assert reads["ambient"]["context_block_id"] == block["block_id"]
    assert "query" not in reads["deliberate"]
    assert "focus" not in reads["ambient"]
    reinforcement = next(event["details"] for event in svc.memory_history(ADMIN, mid)
                         if event["action"] == "REINFORCE")
    assert reinforcement["signal"] == "useful"
    assert "note" not in reinforcement


def test_minimized_details_extend_an_existing_subject_chain(svc, monkeypatch):
    subject = "subject:user/dana"
    memory_id = str(uuid4())
    private_text = "PRIVATE_PAYLOAD_SENTINEL"
    with svc.pool.connection() as conn:
        cur = conn.cursor()
        # Emulate an event persisted by a version predating minimization.
        with monkeypatch.context() as legacy:
            legacy.setattr(events, "_audit_details", lambda action, details: details)
            events.append(cur, actor=ADMIN.actor, action="READ", scope_id=subject,
                          details={"memory_ids": [memory_id], "query": private_text})
        tombstone = events.append(
            cur, actor=ADMIN.actor, action="TOMBSTONE", scope_id=subject,
            memory_id=memory_id, details={"from": "active", "legal_basis": "gdpr_art_17",
                                          "reason": private_text, "justification": private_text},
        )
        proposal = events.append(
            cur, actor=ADMIN.actor, action="PROPOSE", scope_id=subject, memory_id=memory_id,
            details={"judge": {"model": "jev-1.13.0", "choice": "contradiction",
                               "probabilities": {"contradiction": 1.0, "input": private_text},
                               "usage": {"input_tokens": 40, "input": private_text},
                               "prompt": private_text}},
        )
        assert tombstone["details"] == {"from": "active", "legal_basis": "gdpr_art_17"}
        assert proposal["details"] == {"judge": {
            "model": "jev-1.13.0", "choice": "contradiction",
            "probabilities": {"contradiction": 1.0}, "usage": {"input_tokens": 40},
        }}
        assert events.verify_chain(cur, subject)
        conn.rollback()


def test_policy_simulation_replays_recorded_categories(svc):
    category = "audit-simulation-category"
    outcome = svc.remember(
        SAGE_FOR_DANA, DEPLOYS_FLOW, content="The equipment cabinet has a paper inventory",
        kind="semantic", origin_kind="explicit_user_ask", categories=[category],
        subjects=["user:dana"],
    )
    assert outcome["decision"] == "allow"
    decision = next(event for event in svc.audit_events(ADMIN, action="POLICY_DECISION")
                    if event["details"].get("categories") == [category])
    assert decision["details"]["subjects"] == ["user:dana"]
    assert decision["details"]["participants"] == list(DEPLOYS_FLOW.participants)

    report = svc.simulate_policy(ADMIN, {
        "policy": "category-review",
        "layer": "agent",
        "applies_to": SAGE_FOR_DANA.actor,
        "learning": {"strategies": [
            {"name": "deny-category", "categories": [category], "decision": "deny"},
        ]},
    })
    category_changes = [change for change in report["changed"]
                        if change["new_rule"].startswith("agent/deny-category")]
    assert [(change["event_id"], change["old"], change["new"]) for change in category_changes] == [
        (decision["event_id"], "allow", "deny"),
    ]
