"""``POST /api/owner/compact-context`` — state-aware manual compaction for a room.

Triggered from the Context capsule's floating hint (Option A). Never performs
mechanical truncation or silent summarization (BIBLE P1/P5):

- If a live root task is actively running in the target room (pooled ``RUNNING``
  or in-process ``direct_chat_turns()``), writes a typed ``KIND_COMPACT_CONTEXT``
  control to that root's mailbox so the mind folds older tool context via
  ``compact_context(working_note=...)`` at its next tool boundary.
- Otherwise (room is idle), inspects the room's open rows and unfolded pages.
  If a manual compaction task is already pending in the room, returns
  ``already_queued``. If the room has no open rows and fewer than two unfolded
  pages, returns ``nothing_to_compact``. Otherwise admits a focused room-memory
  compaction task so Viper authors the sourced ``chronicle_write`` page/part.
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
import uuid
from typing import Any, Dict, Optional, Tuple

from starlette.requests import Request
from starlette.responses import JSONResponse

from ouroboros.gateway._helpers import json_error, json_exception, request_drive_root, request_json_or
from ouroboros.task_results import (
    STATUS_SCHEDULED,
    load_task_result,
    resolve_task_lineage,
    write_task_result,
)
from ouroboros.utils import utc_now_iso

log = logging.getLogger(__name__)

_REQUEST_ID_MAX = 128
_MAIN_CHAT_ID = 1


def _find_room_live_tasks_locked(chat_id: int) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Return ``(running_root, pending_compaction_task_id)`` for ``chat_id``.

    Must be called while holding ``supervisor.queue._queue_lock``.
    """
    from supervisor import queue as q
    from supervisor.workers import direct_chat_turns

    def _is_room_root(task: Dict[str, Any], tid: str) -> bool:
        try:
            task_chat = int(task.get("chat_id") or _MAIN_CHAT_ID)
        except (TypeError, ValueError):
            task_chat = _MAIN_CHAT_ID
        if task_chat != chat_id:
            return False
        lineage = resolve_task_lineage(
            tid,
            metadata=task.get("metadata"),
            root_task_id=task.get("root_task_id"),
            parent_task_id=task.get("parent_task_id"),
            delegation_role=task.get("delegation_role"),
            original_task_id=task.get("original_task_id"),
            timeout_retry_from=task.get("timeout_retry_from"),
        )
        return bool(lineage["is_root_task"])

    def _is_parked(meta: Optional[Dict[str, Any]], task: Dict[str, Any]) -> bool:
        """A root parked in an owner wait, sleep or Pause stays in RUNNING for custody,
        but is NOT actively executing a round and must never be woken by a compaction nudge."""
        for holder in (meta, task):
            if not isinstance(holder, dict):
                continue
            if holder.get("owner_wait") or holder.get("sleep_wait") or holder.get("paused"):
                return True
        return False

    # 1. Pooled running root in this room (skipping parked owner-wait / sleep / Pause roots).
    for tid, meta in (q.RUNNING or {}).items():
        if not isinstance(meta, dict):
            continue
        task = meta.get("task")
        if isinstance(task, dict) and _is_room_root(task, str(tid)) and not _is_parked(meta, task):
            return dict(task, id=str(task.get("id") or tid)), None

    # 2. In-process direct chat turn in this room (skipping parked turns).
    for turn in direct_chat_turns() or []:
        if not isinstance(turn, dict):
            continue
        tid = str(turn.get("id") or turn.get("task_id") or "")
        if tid and _is_room_root(turn, tid) and not _is_parked(None, turn):
            return dict(turn, id=tid), None

    # 3. Already-queued manual compaction task in this room.
    for row in list(q.PENDING or []):
        if not isinstance(row, dict):
            continue
        tid = str(row.get("id") or "")
        if not tid or not _is_room_root(row, tid):
            continue
        md = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        if md.get("manual_compaction"):
            return None, tid

    return None, None


def _room_compaction_needed(drive_root: pathlib.Path, chat_id: int) -> Tuple[int, int]:
    """Return ``(open_rows_count, unfolded_pages_count)`` for ``chat_id``."""
    from ouroboros.chronicle_store import ChronicleStore
    from ouroboros.memory_inventory import open_room_rows

    room = str(chat_id)
    open_rows = len(open_room_rows(drive_root, room))
    store = ChronicleStore(drive_root)
    unfolded_pages = sum(
        1
        for rec in store.room_records(room)
        if isinstance(rec, dict) and rec.get("kind") == "page" and not rec.get("folded_into")
    )
    return open_rows, unfolded_pages


def _build_compaction_prompt(chat_id: int, project_id: str, open_rows: int, unfolded_pages: int) -> str:
    room_label = f"project room `{project_id}` (chat_id={chat_id})" if project_id else "Main (chat_id=1)"
    parts = []
    if open_rows > 0:
        parts.append(f"{open_rows} open verbatim row(s)")
    if unfolded_pages >= 2:
        parts.append(f"{unfolded_pages} unfolded chronicle page(s)")
    inventory = " and ".join(parts) if parts else "open room memory"
    return (
        f"The owner requested manual room memory compaction for {room_label} ({inventory}).\n\n"
        "Inspect the room's open rows (`memory_read(room_id=..., rows=true)`) and/or adjacent unfolded pages "
        "(`memory_read(room_id=...)`). Seal closed arcs into concise, accurate chronicle pages using "
        "`chronicle_write(kind='page', ...)` with exact decisive quotes and explicit authorship, and fold "
        "adjacent older pages into a part with `chronicle_write(kind='part', ...)` where helpful so future "
        "turns in this room start with a smaller context footprint. Preserve all unresolved questions, "
        "active decisions, and exact source addresses (BIBLE P1). Do not start unrelated work; reply "
        "briefly with what was compacted."
    )


def _api_owner_compact_context_sync(request: Request, body: Any) -> JSONResponse:
    from ouroboros.composer_cognition import request_project_id
    from ouroboros.gateway.client_contracts import OwnerCompactContextRequest
    from ouroboros.gateway.schema import validate_ingress
    from ouroboros.owner_mailbox import KIND_COMPACT_CONTEXT, write_owner_message
    from ouroboros.project_admission import project_scope_admission
    from ouroboros.contracts.task_contract import attach_task_contract
    from supervisor import queue as q

    if not isinstance(body, dict):
        return json_error("JSON body must be an object.", 400, reason_code="invalid_request_body")
    unexpected = [k for k in body if k not in {"project_id", "request_id"}]
    if unexpected:
        return json_error(
            f"unexpected fields: {', '.join(sorted(unexpected))}",
            400,
            reason_code="unexpected_fields",
        )
    schema_errors = validate_ingress(body, OwnerCompactContextRequest)
    if schema_errors:
        return json_error(
            f"invalid request body: {schema_errors[0]}",
            400,
            reason_code="invalid_request_body",
        )
    try:
        project_id = request_project_id(body)
    except ValueError as exc:
        return json_error(str(exc), 400, reason_code="invalid_project_id")

    request_id = str(body.get("request_id") or "").strip()
    if len(request_id) > _REQUEST_ID_MAX:
        return json_error("request_id is too long.", 400, reason_code="invalid_request_id")
    if not request_id:
        request_id = uuid.uuid4().hex[:16]

    drive_root = request_drive_root(request)
    project_basis: Optional[Dict[str, Any]] = None
    chat_id = _MAIN_CHAT_ID
    workspace_root = ""

    if project_id:
        from ouroboros.projects_registry import PROJECT_ACTIVE

        try:
            project_basis = project_scope_admission(drive_root, project_id=project_id)
        except Exception as exc:
            return json_error(str(exc), 404, code="project_unavailable", reason_code="project_unavailable")
        project_row = project_basis.get("project") if isinstance(project_basis, dict) else None
        if not isinstance(project_row, dict) or str(project_row.get("lifecycle") or "") != PROJECT_ACTIVE:
            return json_error(
                f"Project {project_id!r} is unavailable or closed.",
                404,
                code="project_unavailable",
                reason_code="project_unavailable",
            )
        chat_id = int(project_row["chat_id"])
        workspace_root = str(project_row.get("working_dir") or "")

    # Step 1: Check live room state under queue lock.
    with q._queue_lock:
        running_root, pending_compact_id = _find_room_live_tasks_locked(chat_id)
        if running_root is not None:
            target_id = str(running_root.get("id") or "")
            drive = q._task_drive_for_task(running_root, target_id)
            if not write_owner_message(
                drive,
                "owner_compact_context",
                target_id,
                msg_id=f"compact:{request_id}",
                kind=KIND_COMPACT_CONTEXT,
            ):
                return json_error(
                    "Could not write compaction nudge to the running task's mailbox.",
                    503,
                    reason_code="mailbox_write_failed",
                )
            return JSONResponse({
                "ok": True,
                "action": "nudged_running_task",
                "project_id": project_id,
                "chat_id": chat_id,
                "task_id": target_id,
                "message": "Compaction requested for the running task (will fold at next tool boundary).",
            })
        if pending_compact_id:
            return JSONResponse({
                "ok": True,
                "action": "already_queued",
                "project_id": project_id,
                "chat_id": chat_id,
                "task_id": pending_compact_id,
                "message": "Room memory compaction is already queued.",
            })

    # Step 2: Room is idle — check whether there is anything to compact.
    try:
        open_rows, unfolded_pages = _room_compaction_needed(drive_root, chat_id)
    except Exception as exc:
        log.warning("compact-context room inspection failed for chat %s", chat_id, exc_info=True)
        return json_exception(exc, 503)

    if open_rows == 0 and unfolded_pages < 2:
        return JSONResponse({
            "ok": True,
            "action": "nothing_to_compact",
            "project_id": project_id,
            "chat_id": chat_id,
            "task_id": "",
            "message": "Nothing to compact — no open rows or multiple unfolded pages.",
        })

    # Step 3: Admit a focused room-memory compaction task.
    task_id = uuid.uuid4().hex[:16]
    admission_token = uuid.uuid4().hex
    reservation = q.reserve_task_admission(
        task_id,
        admission_token,
        require_worker_pool=True,
        drive_root=drive_root,
    )
    if reservation.get("status") != "reserved":
        reason = str(reservation.get("reason") or "admission_reservation_failed")
        status_code = 503 if reason.startswith("worker_pool_") else 409
        return json_error(f"Could not start compaction task: {reason}", status_code, reason_code=reason)

    now_iso = utc_now_iso()
    description = _build_compaction_prompt(chat_id, project_id, open_rows, unfolded_pages)
    metadata: Dict[str, Any] = {
        "manual_compaction": True,
        "request_id": request_id,
        "objective_author": "host_manual_compaction",
        "origin": {
            "initiator": "owner_manual_compaction",
            "owner_ingress": True,
            "task_type": "task",
        },
    }
    task: Dict[str, Any] = {
        "id": task_id,
        "type": "task",
        "chat_id": chat_id,
        "text": description,
        "description": description,
        "title": "Compact room memory",
        "suggested_name": "Compact room memory",
        "created_at": now_iso,
        "depth": 0,
        "parent_task_id": None,
        "root_task_id": task_id,
        "delegation_role": "root",
        "workspace_root": workspace_root,
        "workspace_mode": "shared" if workspace_root else "",
        "memory_mode": "shared",
        "project_id": project_id,
        **({"_project_admission": project_basis} if project_id and project_basis else {}),
        "metadata": metadata,
        "drive_root": str(drive_root),
        "_require_unique_task_id": True,
        "_require_worker_pool": True,
        "_admission_token": admission_token,
    }
    try:
        task = attach_task_contract(task)
    except Exception as exc:
        q.release_task_admission(task_id, admission_token)
        return json_exception(exc, 503)

    with q.prepared_root_billing(task), q._queue_lock:
        # Re-check under the lock in case a task started or queued while inspecting.
        running_root, pending_compact_id = _find_room_live_tasks_locked(chat_id)
        if running_root is not None:
            q.release_task_admission(task_id, admission_token)
            target_id = str(running_root.get("id") or "")
            drive = q._task_drive_for_task(running_root, target_id)
            if not write_owner_message(
                drive,
                "owner_compact_context",
                target_id,
                msg_id=f"compact:{request_id}",
                kind=KIND_COMPACT_CONTEXT,
            ):
                return json_error(
                    "Could not write compaction nudge to the running task's mailbox.",
                    503,
                    reason_code="mailbox_write_failed",
                )
            return JSONResponse({
                "ok": True,
                "action": "nudged_running_task",
                "project_id": project_id,
                "chat_id": chat_id,
                "task_id": target_id,
                "message": "Compaction requested for the running task (will fold at next tool boundary).",
            })
        if pending_compact_id:
            q.release_task_admission(task_id, admission_token)
            return JSONResponse({
                "ok": True,
                "action": "already_queued",
                "project_id": project_id,
                "chat_id": chat_id,
                "task_id": pending_compact_id,
                "message": "Room memory compaction is already queued.",
            })

        try:
            admitted = q.enqueue_task(task)
            if isinstance(admitted, dict) and admitted.get("_admission_blocked"):
                reason = str(admitted.get("reason_code") or admitted.get("reason") or "admission_blocked")
                return json_error(f"Could not start compaction task: {reason}", 409, reason_code=reason)
            if q.persist_queue_snapshot(reason="owner_compact_context") is not True:
                raise RuntimeError("Queue snapshot persistence was not confirmed")
            write_task_result(
                drive_root,
                task_id,
                STATUS_SCHEDULED,
                created_at=now_iso,
                chat_id=chat_id,
                title="Compact room memory",
                suggested_name="Compact room memory",
                project_id=project_id,
                root_task_id=task_id,
                delegation_role="root",
                metadata=metadata,
            )
            from ouroboros.project_attention import note_admission
            note_admission(drive_root, admitted)
        except Exception as exc:
            return json_exception(exc, 503)
        finally:
            q.release_task_admission(task_id, admission_token)

    return JSONResponse({
        "ok": True,
        "action": "started_room_compaction",
        "project_id": project_id,
        "chat_id": chat_id,
        "task_id": task_id,
        "message": "Started room memory compaction.",
    })


async def api_owner_compact_context(request: Request) -> JSONResponse:
    """POST /api/owner/compact-context — state-aware manual compaction for a room."""
    body = await request_json_or(request, {})
    return await asyncio.to_thread(_api_owner_compact_context_sync, request, body)


__all__ = ["api_owner_compact_context"]
