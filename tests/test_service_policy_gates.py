from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from conftest import ADMIN, DANA, DEPLOYS_FLOW, SAGE_FOR_DANA, SYSTEM
from memoramum import policy
from memoramum.principals import Flow, Principal
from memoramum.service import AccessDenied


ROOT = Principal("user:root")
EVE = Principal("user:eve")
AGENT = Principal("agent:policy-check", "user:dana")


@pytest.fixture(scope="module")
def enrolled(svc):
    for relation in ("reader_agent", "writer_agent"):
        svc.set_relation(SYSTEM, DEPLOYS_FLOW.container, relation, AGENT.actor)
    return svc


def _remember(svc, content, *, principal=AGENT, flow=DEPLOYS_FLOW, **kwargs):
    return svc.remember(principal, flow, content=content, kind="semantic",
                        origin_kind="explicit_user_ask", **kwargs)


def test_scope_and_enrollment_changes_require_platform_authority(svc):
    with pytest.raises(AccessDenied):
        svc.create_scope(SAGE_FOR_DANA, scope_id="channel/unauthorized", family="container")
    with pytest.raises(AccessDenied):
        svc.set_relation(EVE, "org:acme", "owner", EVE.actor)
    row = svc.create_scope(ROOT, scope_id="channel/admin-provisioned", family="container",
                           parent_scope_id="workspace/T024B")
    svc.set_relation(ROOT, row["id"], "reader_agent", AGENT.actor)


def test_agent_cannot_submit_platform_verified_episode(svc):
    with pytest.raises(AccessDenied):
        svc.register_episode(SAGE_FOR_DANA, scope_id=DEPLOYS_FLOW.container,
                             source_kind="slack_message", external_ref={}, author=EVE.actor)


def test_write_cannot_link_episode_from_unrelated_scope(svc):
    episode = svc.register_episode(SYSTEM, scope_id="dm/D111", source_kind="slack_message",
                                   external_ref={}, author=DANA.actor)
    with pytest.raises(AccessDenied, match="outside the accessible flow scopes"):
        _remember(svc, "A channel fact with an unrelated episode", principal=DANA,
                  source_episode_ids=[episode["id"]])


@pytest.mark.parametrize("surface", [None, "gitlab"])
def test_private_scope_uses_stored_membership_watermark(svc, surface):
    scope_id = "dm/D111"
    flow = Flow(container=scope_id, surface=surface)
    svc.record_membership_sync(SYSTEM, surface="slack")
    mid = _remember(svc, f"The private handover location for {surface} is recorded here",
                    principal=DANA, flow=flow)["memory_id"]
    assert mid in {h["id"] for h in svc.recall(DANA, flow, query="private handover location")}
    with svc.pool.connection() as conn:
        conn.execute("UPDATE membership_sync SET synced_at=now() - interval '1 hour'"
                     " WHERE surface='slack'")
    try:
        assert mid not in {h["id"] for h in svc.recall(DANA, flow, query="private handover location")}
        with pytest.raises(AccessDenied):
            svc.get_memory(DANA, mid)
    finally:
        svc.record_membership_sync(SYSTEM, surface="slack")


def test_direct_agent_reads_apply_read_policy(enrolled):
    svc = enrolled
    out = _remember(svc, "The rollout checklist is confidential", sensitivity="confidential")
    mid = out["memory_id"]
    svc.put_policy(ROOT, {"policy": "read-ceiling", "layer": "agent", "applies_to": AGENT.actor,
                          "read": {"sensitivity_ceiling": "internal"}})
    with pytest.raises(AccessDenied):
        svc.status(AGENT, memory_id=mid)
    assert mid not in {m["id"] for m in svc.status(AGENT, scope=DEPLOYS_FLOW.container)["memories"]}
    assert svc.get_memory(ADMIN, mid)["content"] == "The rollout checklist is confidential"


def test_policy_statement_failure_leaves_read_transaction_usable(svc, monkeypatch):
    flow = Flow(container=SAGE_FOR_DANA.actor)
    mid = _remember(svc, "The notebook records the blue noticeboard", principal=SAGE_FOR_DANA,
                    flow=flow)["memory_id"]

    def broken_statement(cur, **kwargs):
        cur.execute("SELECT 1 / 0")

    monkeypatch.setattr(policy, "load_layers", broken_statement)
    hits = svc.recall(SAGE_FOR_DANA, DEPLOYS_FLOW, query="blue noticeboard")
    assert mid in {h["id"] for h in hits}
    assert {h["scope_id"] for h in hits} == {SAGE_FOR_DANA.actor}


def test_promotion_queue_does_not_show_prompt_to_destination_only_member(svc):
    mid = _remember(svc, "The channel planning notes are ready", principal=SAGE_FOR_DANA)["memory_id"]
    target = "workspace/T024B"
    pending = svc.promote(SAGE_FOR_DANA, DEPLOYS_FLOW, memory_id=mid, target_scope=target)
    assert pending["decision"] == "ask"
    assert pending["pending_id"] not in {p["id"] for p in svc.pending_queue(EVE, scope_id=target)}
    assert pending["pending_id"] in {p["id"] for p in svc.pending_queue(DANA, scope_id=target)}
    svc.confirm_pending(DANA, pending["pending_id"], approved=False)


def _ask_policy(svc, decision):
    svc.put_policy(ROOT, {"policy": "confirm-policy", "layer": "agent", "applies_to": AGENT.actor,
                          "learning": {"strategies": [{"name": "review", "decision": decision}]}})


def test_pending_write_observes_freeze_and_current_learning_policy(enrolled):
    svc = enrolled
    _ask_policy(svc, "ask")
    out = _remember(svc, "The escalation rotation will change this week")
    assert out["decision"] == "ask"
    svc.set_agent_freeze(ROOT, AGENT.actor, frozen=True)
    try:
        with pytest.raises(AccessDenied, match="write-frozen"):
            svc.confirm_pending(DANA, out["pending_id"], approved=True)
    finally:
        svc.set_agent_freeze(ROOT, AGENT.actor, frozen=False)
    _ask_policy(svc, "deny")
    with pytest.raises(AccessDenied, match="learning policy"):
        svc.confirm_pending(DANA, out["pending_id"], approved=True)
    assert not svc.confirm_pending(DANA, out["pending_id"], approved=False)["approved"]


def test_pending_action_can_only_be_resolved_once(enrolled):
    svc = enrolled
    _ask_policy(svc, "ask")
    pending_id = _remember(svc, "The incident room reservation is tentative")["pending_id"]
    ready = Barrier(2, timeout=5)

    def decline():
        ready.wait()
        try:
            svc.confirm_pending(DANA, pending_id, approved=False)
        except ValueError as exc:
            assert "already resolved" in str(exc)
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(decline) for _ in range(2)]
        assert sum(future.result(timeout=10) for future in futures) == 1
