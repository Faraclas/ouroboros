"""``POST /api/owner/compact-context`` — state-aware manual compaction for a room.

Triggered from the Context capsule's floating hint (Option A). Never performs
mechanical truncation or silent summarization (BIBLE P1/P5):

- If a live root task is actively running in the target room (pooled ``RUNNING``
  or in-process ``direct_chat_turns()``), writes a typed ``KIND_COMPACT_CONTEXT``
  control to that root's mailbox so the mind can fold older tool context via
  ``compact_context(working_note=...)``.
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
import threading
import uuid
from typing import Any, Dict, Optional, Tuple

from starlette.requests import Request
from starlette.responses import JSONResponse

from ouroboros.gateway._helpers import json_error, json_exception, request_drive_root
from ouroboros.task_results import (
    STATUS_SCHEDULED,
    resolve_task_lineage,
)
from ouroboros.utils import utc_now_iso

log = logging.getLogger(__name__)

_REQUEST_ID_MAX = 128
_MAIN_CHAT_ID = 1
_ROOM_COMPACT_LOCKS_GUARD = threading.Lock()
_ROOM_COMPACT_LOCKS: Dict[int, threading.Lock] = {}


def _room_compact_lock(chat_id: int) -> threading.Lock:
    with _ROOM_COMPACT_LOCKS_GUARD:
        lock = _ROOM_COMPACT_LOCKS.get(chat_id)
        if lock is None:
            lock = threading.Lock()
            _ROOM_COMPACT_LOCKS[chat_id] = lock
        return lock


def _find_room_live_tasks_locked(chat_id: int) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Return ``(running_root, pending_compaction_task_id)`` for ``chat_id``.

    Must be called while holding ``supervisor.queue._queue_lock``.
    """
    from supervisor import queue as q
    from supervisor.active_activity import get_direct_activity_registry, is_parked_direct_entry, is_parked_owner_wait
    from supervisor.worker_owner_wait import waiting_on_owner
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

    def _is_pooled_parked(meta: Dict[str, Any]) -> bool:
        """A root parked in an owner wait, sleep or Pause stays in RUNNING for custody,
        but is NOT actively executing a round and must never be woken by a compaction nudge."""
        attempt = int(meta.get("attempt") or 1)
        return waiting_on_owner(meta, attempt) or bool(meta.get("sleep_wait")) or bool(meta.get("paused"))

    def _is_direct_parked(tid: str, turn: Dict[str, Any]) -> bool:
        entry = get_direct_activity_registry().get(tid)
        if entry is not None and entry.parked_wait is not None:
            return is_parked_direct_entry(entry)
        if turn.get("owner_wait") is not None:
            return is_parked_owner_wait(tid, turn.get("owner_wait"))
        return bool(turn.get("sleep_wait")) or bool(turn.get("paused"))

    # 1. Pooled running root in this room (skipping parked owner-wait / sleep / Pause roots).
    for tid, meta in (q.RUNNING or {}).items():
        if not isinstance(meta, dict):
            continue
        task = meta.get("task")
        if isinstance(task, dict) and _is_room_root(task, str(tid)) and not _is_pooled_parked(meta):
            return dict(task, id=str(task.get("id") or tid)), None

    # 2. In-process direct chat turn in this room (skipping parked turns).
    for turn in direct_chat_turns() or []:
        if not isinstance(turn, dict):
            continue
        tid = str(turn.get("id") or turn.get("task_id") or "")
        if tid and _is_room_root(turn, tid) and not _is_direct_parked(tid, turn):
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


def _room_compaction_needed(drive_root: pathlib.Path, chat_id: int) -> Tuple[bool, bool]:
    """Bounded check: ``(has_open_rows, has_multiple_unfolded_pages)`` for ``chat_id``."""
    from ouroboros.memory_inventory import room_compaction_needed

    return room_compaction_needed(drive_root, str(chat_id))


def _build_compaction_prompt(chat_id: int, project_id: str, has_open: bool, has_multiple_unfolded: bool) -> str:
    room_label = f"project room `{project_id}` (chat_id={chat_id})" if project_id else "Main (chat_id=1)"
    parts = []
    if has_open:
        parts.append("open verbatim rows")
    if has_multiple_unfolded:
        parts.append("multiple unfolded chronicle pages")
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
                "message": "Compaction request queued for the running task.",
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
        has_open, has_multiple_unfolded = _room_compaction_needed(drive_root, chat_id)
    except Exception as exc:
        log.warning("compact-context room inspection failed for chat %s", chat_id, exc_info=True)
        return json_exception(exc, 503)

    if not has_open and not has_multiple_unfolded:
        return JSONResponse({
            "ok": True,
            "action": "nothing_to_compact",
            "project_id": project_id,
            "chat_id": chat_id,
            "task_id": "",
            "message": "Nothing to compact — no open rows or multiple unfolded pages.",
        })

    # Step 3: Admit a focused room-memory compaction task.
    from ouroboros.gateway.tasks import _enqueue_api_task_durably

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
    description = _build_compaction_prompt(chat_id, project_id, has_open, has_multiple_unfolded)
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

    with _room_compact_lock(chat_id):
        with q._queue_lock:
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
                    "message": "Compaction request queued for the running task.",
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

        result_fields = {
            "created_at": now_iso,
            "chat_id": chat_id,
            "title": "Compact room memory",
            "suggested_name": "Compact room memory",
            "project_id": project_id,
            **({"_project_admission": project_basis} if project_id and project_basis else {}),
            "description": description,
            "workspace_root": workspace_root,
            "workspace_mode": "shared" if workspace_root else "",
            "memory_mode": "shared",
            "root_task_id": task_id,
            "delegation_role": "root",
            "task_contract": task.get("task_contract"),
            "metadata": metadata,
            "api_admission": {"token": admission_token, "status": "accepted"},
            "result": "Room memory compaction task accepted and durably scheduled.",
        }
        try:
            admitted = _enqueue_api_task_durably(
                task,
                drive_root=drive_root,
                task_id=task_id,
                admission_token=admission_token,
                result_fields=result_fields,
            )
            if admitted.get("_admission_uncertain"):
                return JSONResponse(
                    {
                        "ok": False,
                        "task_id": task_id,
                        "status": "unconfirmed",
                        "error": "Compaction task admission persistence is unconfirmed; its resources were retained.",
                        "detail": admitted["_admission_uncertain"],
                    },
                    status_code=503,
                )
            if isinstance(admitted, dict) and admitted.get("_admission_blocked"):
                q.release_task_admission(task_id, admission_token)
                reason = str(admitted.get("reason_code") or admitted.get("reason") or "admission_blocked")
                return json_error(f"Could not start compaction task: {reason}", 409, reason_code=reason)
        except Exception as exc:
            log.warning("Compaction task admission settlement is unconfirmed for %s", task_id, exc_info=True)
            return JSONResponse(
                {
                    "ok": False,
                    "task_id": task_id,
                    "status": "unconfirmed",
                    "error": f"Compaction task admission settlement is unconfirmed: {exc}",
                },
                status_code=503,
            )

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
    from ouroboros.gateway.widget_assets import _from_parent_page

    if not _from_parent_page(request):
        return json_error("Cross-origin requests are forbidden.", 403, reason_code="cross_origin_forbidden")
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        return json_error("Expected application/json.", 400, reason_code="invalid_request_body")
    try:
        body = await request.json()
    except Exception:
        return json_error("Expected a valid JSON object.", 400, reason_code="invalid_request_body")
    return await asyncio.to_thread(_api_owner_compact_context_sync, request, body)


__all__ = ["api_owner_compact_context"]
