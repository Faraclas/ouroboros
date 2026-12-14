"""Tests for POST /api/owner/compact-context and KIND_COMPACT_CONTEXT mailbox drain."""

from __future__ import annotations

import pathlib
from types import SimpleNamespace
from unittest.mock import patch

from starlette.applications import Starlette
from starlette.testclient import TestClient

from ouroboros.gateway.router import collect_routes
from ouroboros.loop_messages import owner_authority_kinds
from ouroboros.owner_mailbox import (
    KIND_COMPACT_CONTEXT,
    drain_owner_entries,
    reset_attempt_controls_for_retry,
    write_owner_message,
)
from ouroboros.owner_wait import _wait_entries


def _make_client(tmp_path: pathlib.Path) -> TestClient:
    app = Starlette(routes=collect_routes(data_dir=tmp_path))
    app.state.drive_root = tmp_path
    app.state.repo_dir = pathlib.Path(__file__).resolve().parents[1]
    return TestClient(app)


def test_compact_context_idle_nothing_to_compact(tmp_path: pathlib.Path) -> None:
    client = _make_client(tmp_path)
    with patch("ouroboros.gateway.context_compaction._find_room_live_tasks_locked", return_value=(None, None)), \
         patch("ouroboros.gateway.context_compaction._room_compaction_needed", return_value=(False, False)):
        resp = client.post("/api/owner/compact-context", json={})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["action"] == "nothing_to_compact"
    assert data["chat_id"] == 1
    assert data["project_id"] == ""
    assert data["task_id"] == ""


def test_compact_context_idle_starts_room_compaction_and_dedupes_pending(tmp_path: pathlib.Path) -> None:
    from supervisor import queue as q

    client = _make_client(tmp_path)
    enqueued = []

    def fake_enqueue(task, **_kwargs):
        enqueued.append(task)
        q.PENDING.append(task)
        return task

    with patch.object(q, "RUNNING", {}), \
         patch.object(q, "PENDING", []), \
         patch("supervisor.workers.direct_chat_turns", return_value=[]), \
         patch("ouroboros.gateway.context_compaction._room_compaction_needed", return_value=(True, False)), \
         patch.object(q, "reserve_task_admission", return_value={"status": "reserved"}), \
         patch.object(q, "release_task_admission"), \
         patch.object(q, "enqueue_task", side_effect=fake_enqueue), \
         patch.object(q, "persist_queue_snapshot", return_value=True):
        r1 = client.post("/api/owner/compact-context", json={"request_id": "req-1"})
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["ok"] is True
        assert d1["action"] == "started_room_compaction"
        assert d1["chat_id"] == 1
        assert d1["task_id"]
        assert len(enqueued) == 1
        assert enqueued[0]["metadata"]["manual_compaction"] is True
        assert enqueued[0]["title"] == "Compact room memory"

        # Second click while pending returns already_queued without adding a duplicate.
        r2 = client.post("/api/owner/compact-context", json={"request_id": "req-2"})
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["ok"] is True
        assert d2["action"] == "already_queued"
        assert d2["task_id"] == d1["task_id"]
        assert len(enqueued) == 1


def test_compact_context_nudges_running_pooled_root(tmp_path: pathlib.Path) -> None:
    from supervisor import queue as q

    client = _make_client(tmp_path)
    running_task = {
        "id": "run1234567890abc",
        "chat_id": 1,
        "root_task_id": "run1234567890abc",
        "delegation_role": "root",
        "drive_root": str(tmp_path),
    }

    with patch.object(q, "RUNNING", {"run1234567890abc": {"task": running_task}}), \
         patch.object(q, "PENDING", []), \
         patch("supervisor.workers.direct_chat_turns", return_value=[]), \
         patch.object(q, "_task_drive_for_task", return_value=tmp_path):
        resp = client.post("/api/owner/compact-context", json={"request_id": "nudge-1"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["action"] == "nudged_running_task"
    assert data["task_id"] == "run1234567890abc"

    seen: set[str] = set()
    entries = drain_owner_entries(tmp_path, "run1234567890abc", seen, attempt_key=1)
    assert len(entries) == 1
    assert entries[0]["kind"] == KIND_COMPACT_CONTEXT
    assert entries[0]["msg_id"] == "compact:nudge-1"


def test_compact_context_nudges_direct_chat_turn(tmp_path: pathlib.Path) -> None:
    from supervisor import queue as q

    client = _make_client(tmp_path)
    direct_turn = {
        "id": "dir1234567890abc",
        "chat_id": 1,
        "root_task_id": "dir1234567890abc",
        "delegation_role": "root",
        "drive_root": str(tmp_path),
    }

    with patch.object(q, "RUNNING", {}), \
         patch.object(q, "PENDING", []), \
         patch("supervisor.workers.direct_chat_turns", return_value=[direct_turn]), \
         patch.object(q, "_task_drive_for_task", return_value=tmp_path):
        resp = client.post("/api/owner/compact-context", json={"request_id": "direct-1"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["action"] == "nudged_running_task"
    assert data["task_id"] == "dir1234567890abc"


def test_compact_context_rejects_unexpected_fields_and_missing_project(tmp_path: pathlib.Path) -> None:
    client = _make_client(tmp_path)
    bad = client.post("/api/owner/compact-context", json={"extra": "nope"})
    assert bad.status_code == 400
    assert bad.json()["reason_code"] == "unexpected_fields"

    missing = client.post("/api/owner/compact-context", json={"project_id": "nonexistent-room"})
    assert missing.status_code == 404
    assert missing.json()["code"] == "project_unavailable"


def test_drain_owner_messages_handles_compact_context_once(tmp_path: pathlib.Path) -> None:
    import queue as pyqueue
    from ouroboros.loop_round_limits import _drain_incoming_messages

    task_id = "task1234567890ab"
    assert write_owner_message(tmp_path, "owner_compact_context", task_id, msg_id="compact:c1", kind=KIND_COMPACT_CONTEXT)

    messages: list[dict] = [{"role": "user", "content": "working"}]
    seen: set[str] = set()
    owner_ctx = SimpleNamespace(task_attempt=1, _owner_directives=[])

    controls = _drain_incoming_messages(
        messages=messages,
        incoming_messages=pyqueue.Queue(),
        drive_root=tmp_path,
        task_id=task_id,
        event_queue=None,
        _owner_msg_seen=seen,
        owner_ctx=owner_ctx,
    )
    assert controls.get("compact_context") == "compact:c1"
    assert any("compact_context(working_note=...)" in str(m.get("content", "")) for m in messages)
    assert owner_ctx._owner_directives == []

    # Re-draining on a fresh seen-set must NOT re-inject because it was ACKed once.
    messages_after: list[dict] = [{"role": "user", "content": "next"}]
    controls_after = _drain_incoming_messages(
        messages=messages_after,
        incoming_messages=pyqueue.Queue(),
        drive_root=tmp_path,
        task_id=task_id,
        event_queue=None,
        _owner_msg_seen=set(),
        owner_ctx=owner_ctx,
    )
    assert "compact_context" not in controls_after
    assert len(messages_after) == 1


def test_parked_owner_wait_root_is_not_nudged_and_wait_entries_ignores_compact(tmp_path: pathlib.Path) -> None:
    from supervisor import queue as q

    client = _make_client(tmp_path)
    parked_task = {
        "id": "wait1234567890ab",
        "chat_id": 1,
        "root_task_id": "wait1234567890ab",
        "delegation_role": "root",
        "drive_root": str(tmp_path),
    }

    with patch.object(q, "RUNNING", {"wait1234567890ab": {"task": parked_task, "attempt": 1, "owner_wait": {"quiz_id": "q1", "state": "waiting", "task_attempt": 1}}}), \
         patch.object(q, "PENDING", []), \
         patch("supervisor.workers.direct_chat_turns", return_value=[]), \
         patch("ouroboros.gateway.context_compaction._room_compaction_needed", return_value=(False, False)):
        resp = client.post("/api/owner/compact-context", json={"request_id": "parked-1"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["action"] == "nothing_to_compact"

    # Even if KIND_COMPACT_CONTEXT is already in the mailbox, _wait_entries ignores it.
    assert write_owner_message(tmp_path, "owner_compact_context", "wait1234567890ab", msg_id="compact:w1", kind=KIND_COMPACT_CONTEXT)
    ctx = SimpleNamespace(drive_root=tmp_path, task_id="wait1234567890ab", task_attempt=1, _loop_mailbox_seen_ids=set())
    assert _wait_entries(ctx) == []


def test_compact_context_resumed_pooled_wait_is_nudged_and_direct_park_is_skipped(tmp_path: pathlib.Path) -> None:
    from supervisor import queue as q
    from supervisor import workers
    from supervisor.active_activity import get_direct_activity_registry
    from ouroboros.task_results import STATUS_RUNNING, write_task_result

    client = _make_client(tmp_path)
    resumed_task = {
        "id": "resm1234567890ab",
        "chat_id": 1,
        "root_task_id": "resm1234567890ab",
        "delegation_role": "root",
        "drive_root": str(tmp_path),
    }
    resumed_meta = {
        "task": resumed_task,
        "attempt": 1,
        "owner_wait": {"quiz_id": "q1", "state": "resumed", "task_attempt": 1},
    }
    with patch.object(q, "RUNNING", {"resm1234567890ab": resumed_meta}), \
         patch.object(q, "PENDING", []), \
         patch("supervisor.workers.direct_chat_turns", return_value=[]), \
         patch.object(q, "_task_drive_for_task", return_value=tmp_path):
        resp = client.post("/api/owner/compact-context", json={"request_id": "resumed-1"})
    assert resp.status_code == 200
    assert resp.json()["action"] == "nudged_running_task"
    assert resp.json()["task_id"] == "resm1234567890ab"
    assert resp.json()["message"] == "Compaction request queued for the running task."

    # Direct turn parked via DirectActivityRegistry.mark_parked is visible on direct_chat_turns() and skipped.
    reg = get_direct_activity_registry()
    reg.clear()
    tid = "dpark1234567890a"
    write_task_result(tmp_path, tid, STATUS_RUNNING, chat_id=1,
                      owner_wait={"quiz_id": "q1", "state": "waiting", "task_attempt": 1})
    reg.register(tid, 1)
    reg.mark_parked(tid, {"quiz_id": "q1", "state": "waiting", "task_attempt": 1}, drive_root=tmp_path)
    fake_agent = SimpleNamespace(
        _busy=True,
        _current_task_id=tid,
        _accepting_owner_messages=True,
        _current_task_metadata={},
        _current_task_text="hi",
        _current_chat_id=1,
        _task_started_ts=1.0,
        _direct_turn_stamps=None,
    )
    try:
        with patch.object(q, "RUNNING", {}), \
             patch.object(q, "PENDING", []), \
             patch.object(workers, "get_direct_chat_agent", return_value=fake_agent), \
             patch("ouroboros.gateway.context_compaction._room_compaction_needed", return_value=(False, False)):
            turns = workers.direct_chat_turns()
            assert len(turns) == 1
            resp2 = client.post("/api/owner/compact-context", json={"request_id": "dpark-1"})
        assert resp2.status_code == 200
        assert resp2.json()["action"] == "nothing_to_compact"
    finally:
        reg.clear()


def test_compact_context_same_origin_and_json_validation(tmp_path: pathlib.Path) -> None:
    client = _make_client(tmp_path)
    with patch("ouroboros.gateway.context_compaction._find_room_live_tasks_locked", return_value=(None, None)), \
         patch("ouroboros.gateway.context_compaction._room_compaction_needed", return_value=(False, False)):
        # Cross-origin and opaque-origin requests are refused before touching room state.
        r_cross = client.post("/api/owner/compact-context", json={}, headers={"Origin": "https://evil.example"})
        assert r_cross.status_code == 403
        assert r_cross.json()["reason_code"] == "cross_origin_forbidden"

        r_site = client.post("/api/owner/compact-context", json={}, headers={"Sec-Fetch-Site": "cross-site"})
        assert r_site.status_code == 403

        r_null = client.post("/api/owner/compact-context", json={}, headers={"Origin": "null"})
        assert r_null.status_code == 403

        # Invalid JSON / non-JSON / non-object JSON are refused (never coerced to {}).
        r_bad_ct = client.post("/api/owner/compact-context", content=b"{}", headers={"Content-Type": "text/plain"})
        assert r_bad_ct.status_code == 400
        r_bad_json = client.post("/api/owner/compact-context", content=b"{not-json", headers={"Content-Type": "application/json"})
        assert r_bad_json.status_code == 400
        r_list = client.post("/api/owner/compact-context", json=[1, 2])
        assert r_list.status_code == 400

        # Same-origin succeeds.
        r_ok = client.post("/api/owner/compact-context", json={}, headers={"Sec-Fetch-Site": "same-origin"})
        assert r_ok.status_code == 200
        assert r_ok.json()["action"] == "nothing_to_compact"


def test_compact_context_unconfirmed_snapshot_retains_queue_and_dedupes_retry(tmp_path: pathlib.Path) -> None:
    from supervisor import queue as q

    client = _make_client(tmp_path)
    pending: list = []

    def fake_enqueue(task, **_kwargs):
        pending.append(task)
        return task

    with patch.object(q, "RUNNING", {}), \
         patch.object(q, "PENDING", pending), \
         patch("supervisor.workers.direct_chat_turns", return_value=[]), \
         patch("ouroboros.gateway.context_compaction._room_compaction_needed", return_value=(True, False)), \
         patch.object(q, "reserve_task_admission", return_value={"status": "reserved"}), \
         patch.object(q, "release_task_admission") as release_mock, \
         patch.object(q, "enqueue_task", side_effect=fake_enqueue), \
         patch.object(q, "persist_queue_snapshot", return_value=False):
        r1 = client.post("/api/owner/compact-context", json={"request_id": "unc-1"})
        assert r1.status_code == 503
        d1 = r1.json()
        assert d1["status"] == "unconfirmed"
        assert d1["task_id"]
        assert len(pending) == 1
        assert pending[0]["id"] == d1["task_id"]
        release_mock.assert_not_called()

        # Retrying while queued returns already_queued with the same task_id rather than minting a second task.
        r2 = client.post("/api/owner/compact-context", json={"request_id": "unc-2"})
        assert r2.status_code == 200
        assert r2.json()["action"] == "already_queued"
        assert r2.json()["task_id"] == d1["task_id"]
        assert len(pending) == 1


def test_owner_wait_ignores_compact_context_and_reaches_deadline(tmp_path: pathlib.Path) -> None:
    import datetime as dt
    import queue as pyqueue
    from ouroboros import owner_wait
    from ouroboros.task_results import STATUS_RUNNING, write_task_result

    # 1. Pooled worker_owner_wait: KIND_COMPACT_CONTEXT in mailbox must NOT starve deadline timeout.
    tid = "poolwait12345678"
    write_task_result(tmp_path, tid, STATUS_RUNNING, chat_id=1)
    assert write_owner_message(tmp_path, "owner_compact_context", tid, msg_id="compact:pw1", kind=KIND_COMPACT_CONTEXT)
    past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=5)).isoformat()
    checkpoint = {"wait_id": "w1", "task_attempt": 1, "quiz_id": "q1", "wait_deadline_at": past, "source_ref": "sr1"}
    in_q: pyqueue.Queue = pyqueue.Queue()
    out_q: pyqueue.Queue = pyqueue.Queue()
    in_q.put({"type": "owner_wait", "task_id": tid, "task_attempt": 1, "wait_id": "w1", "phase": "parked"})
    in_q.put({"type": "owner_wait", "task_id": tid, "task_attempt": 1, "wait_id": "w1", "phase": "resume_granted", "resume_reason": "timeout"})
    ctx = SimpleNamespace(
        drive_root=tmp_path,
        budget_drive_root=tmp_path,
        task_id=tid,
        task_attempt=1,
        _loop_mailbox_seen_ids=set(),
        pending_events=[],
        model_wait_context=None,
    )
    outcome = owner_wait.worker_owner_wait(0, in_q, out_q, ctx, checkpoint)
    assert outcome == "timeout"
    # Compaction nudge remains drainable on the next active round.
    assert len(drain_owner_entries(tmp_path, tid, set(), attempt_key=1)) == 1

    # 2. Direct direct_owner_wait: KIND_COMPACT_CONTEXT alone must NOT wake; deadline timeout still fires.
    tid2 = "dirwait123456789"
    write_task_result(tmp_path, tid2, STATUS_RUNNING, chat_id=1)
    assert write_owner_message(tmp_path, "owner_compact_context", tid2, msg_id="compact:dw1", kind=KIND_COMPACT_CONTEXT)
    checkpoint2 = {"wait_id": "w2", "task_attempt": 1, "quiz_id": "q2", "wait_deadline_at": past, "source_ref": "sr2"}
    ctx2 = SimpleNamespace(
        drive_root=tmp_path,
        budget_drive_root=tmp_path,
        task_id=tid2,
        task_attempt=1,
        current_chat_id=1,
        _loop_mailbox_seen_ids=set(),
        pending_events=[],
        event_queue=None,
        model_wait_context=SimpleNamespace(control_reason=lambda: ""),
    )
    with patch("supervisor.workers._repo_writer_gate_lock", __import__("threading").Lock()), \
         patch("supervisor.workers.repo_writer_admission_closed", return_value=False):
        outcome2 = owner_wait.direct_owner_wait(ctx2, checkpoint2)
    assert outcome2 == "timeout"
    assert len(drain_owner_entries(tmp_path, tid2, set(), attempt_key=1)) == 1


def test_compact_context_excluded_from_owner_authority_and_revoked_on_retry(tmp_path: pathlib.Path) -> None:
    assert owner_authority_kinds([{"kind": KIND_COMPACT_CONTEXT, "msg_id": "compact:1"}]) == []

    task_id = "retr1234567890ab"
    assert write_owner_message(tmp_path, "owner_compact_context", task_id, msg_id="compact:r1", kind=KIND_COMPACT_CONTEXT)
    assert reset_attempt_controls_for_retry(tmp_path, task_id) == 1
    assert drain_owner_entries(tmp_path, task_id, set(), attempt_key=2) == []
