"""Tests for persistent finish_task(awaiting_reply=True) sidebar owner-attention."""
from __future__ import annotations

import json
import queue
from types import SimpleNamespace


def test_finish_task_awaiting_reply_validation(tmp_path):
    from ouroboros.tools.control_runtime import _finish_task
    from ouroboros.tools.registry import ToolContext

    root_ctx = ToolContext(repo_dir=tmp_path, drive_root=tmp_path, task_id="root-1", is_direct_chat=True)
    ok = json.loads(_finish_task(root_ctx, action="finish", answer="Option A or B?", awaiting_reply=True))
    assert ok["status"] == "completion_requested"
    assert root_ctx._completion_request["awaiting_reply"] is True

    bad_stop = _finish_task(root_ctx, action="stop", rationale="Stopped", answer="Partial", awaiting_reply=True)
    assert "awaiting_reply requires action=finish" in bad_stop

    wake_ctx = ToolContext(
        repo_dir=tmp_path,
        drive_root=tmp_path,
        task_id="wake-1",
        is_direct_chat=True,
        task_metadata={"consciousness_wake": True},
    )
    bad_silent = _finish_task(wake_ctx, action="finish", silent=True, awaiting_reply=True)
    assert "awaiting_reply cannot be combined with silent=true" in bad_silent

    child_ctx = ToolContext(
        repo_dir=tmp_path,
        drive_root=tmp_path,
        task_id="child-1",
        task_metadata={"parent_task_id": "root-1", "root_task_id": "root-1", "delegation_role": "subagent"},
    )
    bad_child = _finish_task(child_ctx, action="finish", answer="Report", awaiting_reply=True)
    assert "awaiting_reply is available only on root tasks" in bad_child


def test_emit_task_results_records_awaiting_reply_only_on_non_quiet_success(tmp_path):
    from ouroboros import obligations
    from ouroboros.agent_task_pipeline import emit_task_results
    from ouroboros.store_import import ensure_current_store

    ensure_current_store(tmp_path, with_children=False)
    env = SimpleNamespace(repo_dir=tmp_path, drive_root=tmp_path, budget_drive_root=None)
    drive_logs = tmp_path / "logs"
    drive_logs.mkdir(parents=True, exist_ok=True)
    trace = {"tool_calls": [], "reasoning_notes": []}

    # 1. Quiet / silent finish must not record awaiting_reply.
    emit_task_results(
        env=env,
        task={"id": "t-quiet", "chat_id": 71, "type": "task", "project_id": "p1"},
        text="",
        usage={"awaiting_reply": True, "wake_silent": True, "terminal_origin": "model_final"},
        llm_trace=dict(trace),
        start_time=0.0,
        drive_logs=drive_logs,
        memory=None,
        llm=None,
        event_queue=queue.Queue(),
        pending_events=[],
        ctx=None,
    )
    assert "71" not in obligations.members(tmp_path, "awaiting_reply")

    # 2. Failed execution must not record awaiting_reply.
    emit_task_results(
        env=env,
        task={"id": "t-fail", "chat_id": 72, "type": "task", "project_id": "p2"},
        text="Failed",
        usage={"awaiting_reply": True, "execution_status": "failed", "terminal_origin": "model_final"},
        llm_trace=dict(trace),
        start_time=0.0,
        drive_logs=drive_logs,
        memory=None,
        llm=None,
        event_queue=queue.Queue(),
        pending_events=[],
        ctx=None,
    )
    assert "72" not in obligations.members(tmp_path, "awaiting_reply")

    # 3. Normal non-quiet root finish records awaiting_reply in custody_root.
    emit_task_results(
        env=env,
        task={"id": "t-ok", "chat_id": 73, "type": "task", "project_id": "provider-backends"},
        text="Option A or B?",
        usage={"awaiting_reply": True, "terminal_origin": "model_final"},
        llm_trace=dict(trace),
        start_time=0.0,
        drive_logs=drive_logs,
        memory=None,
        llm=None,
        event_queue=queue.Queue(),
        pending_events=[],
        ctx=None,
    )
    members = obligations.members(tmp_path, "awaiting_reply")
    assert members["73"]["task_id"] == "t-ok"
    assert members["73"]["project_id"] == "provider-backends"


def test_loop_delivery_carries_awaiting_reply_into_usage(tmp_path):
    from ouroboros.loop_delivery import consume_completion_request, _no_tool_final_answer
    from ouroboros.loop_messages import owner_source_sha256
    from ouroboros.tools.control_runtime import _finish_task
    from ouroboros.tools.registry import ToolRegistry

    registry = ToolRegistry(repo_dir=tmp_path, drive_root=tmp_path)
    registry._ctx.task_id = "root-loop"
    registry._ctx.is_direct_chat = True
    registry._ctx._completion_observation = {
        "owner_source_sha256": owner_source_sha256(registry._ctx),
        "tool_count": 0,
        "subject": {},
    }
    _finish_task(registry._ctx, action="finish", answer="Option A or B?", awaiting_reply=True)

    trace = {"tool_calls": [], "reasoning_notes": []}
    limit_ctx = SimpleNamespace(
        messages=[{"role": "user", "content": "hi"}],
        llm_trace=trace,
        accumulated_usage={},
        drive_root=tmp_path,
        budget_drive_root=tmp_path,
        status_drive_root=tmp_path,
        drive_logs=tmp_path / "logs",
        task_id="root-loop",
        root_task_id="root-loop",
        parent_task_id="",
        incoming_messages=queue.Queue(),
        event_queue=None,
        owner_msg_seen=set(),
        task_type="task",
        round_idx=1,
        max_rounds=None,
        deadline_ts=None,
        billing_group_cap_usd=None,
        hard_deadline_ts=None,
        execution_deadline_ts=None,
    )
    assert consume_completion_request(registry, limit_ctx, trace) is True
    text, usage, _ = _no_tool_final_answer(
        "Option A or B?", limit_ctx, trace, registry, limit_ctx.incoming_messages, limit_ctx.owner_msg_seen, lambda *_: None
    )
    assert text == "Option A or B?"
    assert usage["awaiting_reply"] is True


def test_awaiting_reply_persists_surfaces_filters_closed_and_clears_on_owner_ingress(tmp_path, monkeypatch):
    from ouroboros import dialogue_store, obligations
    from ouroboros.gateway import work_projection as wp
    from ouroboros.store_import import ensure_current_store
    from supervisor import message_bus, message_ingress

    ensure_current_store(tmp_path, with_children=False)
    monkeypatch.setattr(message_bus, "DATA_DIR", tmp_path)

    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "projects.json").write_text(json.dumps({
        "_schema_version": 2,
        "projects": [
            {"id": "provider-backends", "name": "Provider Backends", "chat_id": 77, "lifecycle": "active"},
            {"id": "closed-proj", "name": "Closed", "chat_id": 88, "lifecycle": "tombstoned"},
        ],
    }), encoding="utf-8")

    obligations.add(tmp_path, "awaiting_reply", "77", {
        "task_id": "t-await-1",
        "chat_id": 77,
        "at": "2026-12-15T00:30:00+00:00",
        "project_id": "provider-backends",
    })
    obligations.add(tmp_path, "awaiting_reply", "88", {
        "task_id": "t-closed",
        "chat_id": 88,
        "at": "2026-12-15T00:30:00+00:00",
        "project_id": "closed-proj",
    })

    snap = wp.works_snapshot(tmp_path, [], {})
    assert "88" not in snap["rooms"], "tombstoned projects must not show phantom amber rooms"
    room = snap["rooms"]["77"]
    assert room["activity"] == "idle"
    assert room["mark"] == "none"
    assert room["amber"] is True
    assert room["turn"] == [{"kind": "question", "task_id": "t-await-1"}]

    # Presence/raw dialogue_store.append must not clear owner awaiting_reply.
    dialogue_store.append(tmp_path, "chat", {
        "direction": "in",
        "chat_id": 77,
        "text": "Non-owner participant",
        "ts": "2026-12-15T00:31:00+00:00",
    })
    assert "77" in obligations.members(tmp_path, "awaiting_reply")

    # Owner inbound message via message_ingress.accept_chat clears awaiting_reply.
    message_ingress.accept_chat(77, 1, "Option A", client_message_id="msg-owner-1", source="web")
    assert "77" not in obligations.members(tmp_path, "awaiting_reply")

    snap_after = wp.works_snapshot(tmp_path, [], {})
    assert "77" not in snap_after["rooms"]


def test_missing_registry_does_not_revive_saved_project_questions(tmp_path):
    from ouroboros import obligations, projects_registry as pr
    from ouroboros.gateway.work_projection import works_snapshot
    from ouroboros.store_import import ensure_current_store

    ensure_current_store(tmp_path, with_children=False)
    room = pr.create_project(tmp_path, 'orchard')
    address = str(room['chat_id'])
    for key in ('1', address):
        obligations.add(tmp_path, 'awaiting_reply', key, {'task_id': 'question-' + key})
    assert address in works_snapshot(tmp_path, [], {})['rooms']
    (tmp_path / 'state' / 'projects.json').unlink()
    snap = works_snapshot(tmp_path, [], {})
    assert address not in snap['rooms'] and snap['rooms']['1']['amber']
    assert {'reason': 'awaiting_reply_registry_unavailable'} in snap['works_gaps']
    assert address in obligations.members(tmp_path, 'awaiting_reply')


# --- WI fb5406dc: the mark follows a deliverable question; only a stored, fresh reply clears it ---

class _Crash(BaseException):
    """A worker death at a chosen point (not an Exception: nothing fail-soft swallows it)."""


def _emit_question(tmp_path, task_id, chat_id, *, event_queue=None):
    from ouroboros.agent_task_pipeline import emit_task_results

    env = SimpleNamespace(repo_dir=tmp_path, drive_root=tmp_path, budget_drive_root=None)
    drive_logs = tmp_path / "logs"
    drive_logs.mkdir(parents=True, exist_ok=True)
    emit_task_results(
        env=env, task={"id": task_id, "chat_id": chat_id, "type": "task", "project_id": "p"},
        text="Option A or B?", usage={"awaiting_reply": True, "terminal_origin": "model_final"},
        llm_trace={"tool_calls": [], "reasoning_notes": []}, start_time=0.0, drive_logs=drive_logs,
        memory=None, llm=None, event_queue=event_queue if event_queue is not None else queue.Queue(),
        pending_events=[], ctx=None,
    )


def _owed_rows(tmp_path, task_id):
    from supervisor.terminal_delivery import pending_deliveries
    return [row for row in pending_deliveries(tmp_path) if row.get("task_id") == task_id]


def test_crash_before_outbox_registration_leaves_no_awaiting_reply(tmp_path, monkeypatch):
    import pytest
    from ouroboros import agent_task_pipeline, obligations
    from ouroboros.store_import import ensure_current_store

    ensure_current_store(tmp_path, with_children=False)

    def _die(*_args, **_kwargs):
        raise _Crash("worker died before the answer was owed")

    monkeypatch.setattr(agent_task_pipeline, "register_final_answer_owed", _die)
    with pytest.raises(_Crash):
        _emit_question(tmp_path, "t-crash-a", 91)
    assert "91" not in obligations.members(tmp_path, "awaiting_reply")
    assert _owed_rows(tmp_path, "t-crash-a") == []


def test_unregistered_answer_marks_room_only_after_live_send(tmp_path, monkeypatch):
    from ouroboros import agent_task_pipeline, obligations
    from ouroboros.store_import import ensure_current_store
    from ouroboros.task_finalization import OWED_UNREGISTERED

    ensure_current_store(tmp_path, with_children=False)
    monkeypatch.setattr(agent_task_pipeline, "register_final_answer_owed", lambda *a, **k: OWED_UNREGISTERED)
    monkeypatch.setattr(agent_task_pipeline, "_deliver_answer_first", lambda *a, **k: False)
    _emit_question(tmp_path, "t-unowed", 92)
    assert "92" not in obligations.members(tmp_path, "awaiting_reply"), "neither owed nor sent: no mark"

    monkeypatch.setattr(agent_task_pipeline, "_deliver_answer_first", lambda *a, **k: True)
    _emit_question(tmp_path, "t-live", 93)
    assert obligations.members(tmp_path, "awaiting_reply")["93"]["task_id"] == "t-live"


def test_crash_after_outbox_registration_is_restored_by_replay(tmp_path, monkeypatch):
    import pytest
    from ouroboros import obligations, task_finalization
    from ouroboros.store_import import ensure_current_store
    from supervisor.terminal_delivery import replay_pending_deliveries

    ensure_current_store(tmp_path, with_children=False)

    def _die(*_args, **_kwargs):
        raise _Crash("worker died after owing the answer")

    monkeypatch.setattr(task_finalization, "record_awaiting_reply", _die)
    with pytest.raises(_Crash):
        _emit_question(tmp_path, "t-crash-b", 94)
    monkeypatch.undo()
    assert "94" not in obligations.members(tmp_path, "awaiting_reply")
    (row,) = _owed_rows(tmp_path, "t-crash-b")
    assert row["awaiting_reply"]["task_id"] == "t-crash-b" and row["awaiting_reply"]["chat_id"] == 94

    replay_pending_deliveries(tmp_path, event_queue=queue.Queue())
    members = obligations.members(tmp_path, "awaiting_reply")
    assert members["94"] == row["awaiting_reply"], "replay restores exactly the facts the turn would record"
    replay_pending_deliveries(tmp_path, event_queue=queue.Queue())  # idempotent
    assert obligations.members(tmp_path, "awaiting_reply")["94"] == row["awaiting_reply"]


def test_replay_does_not_restore_a_question_already_answered(tmp_path, monkeypatch):
    from ouroboros import obligations, task_finalization
    from ouroboros.store_import import ensure_current_store
    from supervisor import message_bus, message_ingress
    from supervisor.terminal_delivery import replay_pending_deliveries

    ensure_current_store(tmp_path, with_children=False)
    monkeypatch.setattr(task_finalization, "record_awaiting_reply", lambda *a, **k: False)  # the mark was lost
    _emit_question(tmp_path, "t-answered", 95)
    monkeypatch.undo()
    monkeypatch.setattr(message_bus, "DATA_DIR", tmp_path)
    assert _owed_rows(tmp_path, "t-answered")
    message_ingress.accept_chat(95, 1, "A", client_message_id="msg-95", source="web")

    replay_pending_deliveries(tmp_path, event_queue=queue.Queue())
    assert "95" not in obligations.members(tmp_path, "awaiting_reply")


def test_delivered_question_then_accepted_owner_reply(tmp_path, monkeypatch):
    from ouroboros import obligations
    from ouroboros.store_import import ensure_current_store
    from supervisor import message_bus, message_ingress
    from supervisor.terminal_delivery import register_delivery, replay_pending_deliveries

    ensure_current_store(tmp_path, with_children=False)
    monkeypatch.setattr(message_bus, "DATA_DIR", tmp_path)
    _emit_question(tmp_path, "t-delivered", 96)
    (row,) = _owed_rows(tmp_path, "t-delivered")
    assert obligations.members(tmp_path, "awaiting_reply")["96"]["task_id"] == "t-delivered"

    register_delivery(tmp_path, row["delivery_id"])  # the send handler's receipt retires the owed row
    assert _owed_rows(tmp_path, "t-delivered") == []
    assert "96" in obligations.members(tmp_path, "awaiting_reply"), "delivery keeps the room waiting"

    message_ingress.accept_chat(96, 1, "Option A", client_message_id="msg-96", source="web")
    assert "96" not in obligations.members(tmp_path, "awaiting_reply")
    replay_pending_deliveries(tmp_path, event_queue=queue.Queue())
    assert "96" not in obligations.members(tmp_path, "awaiting_reply"), "a delivered row is never replayed"


def test_duplicate_or_failed_ingress_never_clears_awaiting_reply(tmp_path, monkeypatch):
    import pytest
    from ouroboros import dialogue_store, obligations
    from ouroboros.store import StoreError
    from ouroboros.store_import import ensure_current_store
    from supervisor import message_bus, message_ingress

    ensure_current_store(tmp_path, with_children=False)
    monkeypatch.setattr(message_bus, "DATA_DIR", tmp_path)

    def _ask(task_id):
        obligations.add(tmp_path, "awaiting_reply", "97", {"task_id": task_id, "chat_id": 97, "at": "2026-12-24T00:00:00+00:00"})

    # accept_chat: the first acceptance clears; its redelivery (duplicate receipt) does not.
    _ask("q1")
    first = message_ingress.accept_chat(97, 1, "A", client_message_id="dup-1", source="web")
    assert not first.duplicate and "97" not in obligations.members(tmp_path, "awaiting_reply")
    _ask("q2")
    again = message_ingress.accept_chat(97, 1, "A", client_message_id="dup-1", source="web")
    assert again.duplicate and obligations.members(tmp_path, "awaiting_reply")["97"]["task_id"] == "q2"

    # log_chat's named acceptance: same rule.
    message_ingress.log_chat("in", 97, 1, "B", require_write=True, client_message_id="dup-2", source="web")
    assert "97" not in obligations.members(tmp_path, "awaiting_reply")
    _ask("q3")
    message_ingress.log_chat("in", 97, 1, "B", require_write=True, client_message_id="dup-2", source="web")
    assert obligations.members(tmp_path, "awaiting_reply")["97"]["task_id"] == "q3"

    # A row that was not stored is no reply: the mark stays.
    def _refuse(*_args, **_kwargs):
        raise StoreError("dialogue store unavailable")

    monkeypatch.setattr(dialogue_store, "append", _refuse)
    with pytest.raises(RuntimeError):
        message_ingress.accept_chat(97, 1, "C", client_message_id="lost-1", source="web")
    with pytest.raises(RuntimeError):
        message_ingress.log_chat("in", 97, 1, "C", require_write=True, client_message_id="lost-2", source="web")
    assert obligations.members(tmp_path, "awaiting_reply")["97"]["task_id"] == "q3"


def test_awaiting_reply_keeps_the_latest_question(tmp_path):
    from ouroboros import obligations
    from ouroboros.store_import import ensure_current_store
    from ouroboros.task_finalization import record_awaiting_reply, restore_awaiting_reply

    ensure_current_store(tmp_path, with_children=False)
    older = {"task_id": "old", "chat_id": 98, "at": "2026-12-24T01:00:00+00:00", "project_id": ""}
    newer = {"task_id": "new", "chat_id": 98, "at": "2026-12-24T02:00:00+00:00", "project_id": ""}
    assert record_awaiting_reply(tmp_path, newer)
    assert not restore_awaiting_reply(tmp_path, older), "a replayed older question never replaces a newer one"
    assert not record_awaiting_reply(tmp_path, older)
    assert obligations.members(tmp_path, "awaiting_reply")["98"]["task_id"] == "new"
    newest = {**newer, "task_id": "newest", "at": "2026-12-24T03:00:00+00:00"}
    assert restore_awaiting_reply(tmp_path, newest)
    assert obligations.members(tmp_path, "awaiting_reply")["98"]["task_id"] == "newest"


def test_restore_with_unreadable_replies_keeps_debt_unmarked(tmp_path, monkeypatch):
    from ouroboros import dialogue_store, obligations
    from ouroboros.store import StoreError
    from ouroboros.store_import import ensure_current_store
    from ouroboros.task_finalization import restore_awaiting_reply

    ensure_current_store(tmp_path, with_children=False)

    def _unreadable(*_args, **_kwargs):
        raise StoreError("dialogue store unavailable")

    monkeypatch.setattr(dialogue_store, "inbound_since", _unreadable)
    facts = {"task_id": "q", "chat_id": 99, "at": "2026-12-24T01:00:00+00:00"}
    assert not restore_awaiting_reply(tmp_path, facts), "unknown replies never resurrect a mark"
    assert "99" not in obligations.members(tmp_path, "awaiting_reply")
