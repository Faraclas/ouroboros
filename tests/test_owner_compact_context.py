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
         patch("ouroboros.gateway.context_compaction._room_compaction_needed", return_value=(0, 1)):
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
         patch("ouroboros.gateway.context_compaction._room_compaction_needed", return_value=(12, 0)), \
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

    with patch.object(q, "RUNNING", {"wait1234567890ab": {"task": parked_task, "owner_wait": {"quiz_id": "q1"}}}), \
         patch.object(q, "PENDING", []), \
         patch("supervisor.workers.direct_chat_turns", return_value=[]), \
         patch("ouroboros.gateway.context_compaction._room_compaction_needed", return_value=(0, 0)):
        resp = client.post("/api/owner/compact-context", json={"request_id": "parked-1"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["action"] == "nothing_to_compact"

    # Even if KIND_COMPACT_CONTEXT is already in the mailbox, _wait_entries ignores it.
    assert write_owner_message(tmp_path, "owner_compact_context", "wait1234567890ab", msg_id="compact:w1", kind=KIND_COMPACT_CONTEXT)
    ctx = SimpleNamespace(drive_root=tmp_path, task_id="wait1234567890ab", task_attempt=1, _loop_mailbox_seen_ids=set())
    assert _wait_entries(ctx) == []


def test_compact_context_excluded_from_owner_authority_and_revoked_on_retry(tmp_path: pathlib.Path) -> None:
    assert owner_authority_kinds([{"kind": KIND_COMPACT_CONTEXT, "msg_id": "compact:1"}]) == []

    task_id = "retr1234567890ab"
    assert write_owner_message(tmp_path, "owner_compact_context", task_id, msg_id="compact:r1", kind=KIND_COMPACT_CONTEXT)
    assert reset_attempt_controls_for_retry(tmp_path, task_id) == 1
    assert drain_owner_entries(tmp_path, task_id, set(), attempt_key=2) == []
