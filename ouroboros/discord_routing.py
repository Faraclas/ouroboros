"""Phase 1 Route-to-Discord domain logic: routing state, durable alert outbox, and close cleanup.

Global setting ``OUROBOROS_ROUTE_TO_DISCORD`` and per-project ``route_to_discord`` both
default to ``False``. Toggling Main persists ``OUROBOROS_ROUTE_TO_DISCORD`` and updates
every active project to match; each project can then override independently.

Durable alerts live in ``data/state/discord_alerts.sqlite`` and are enqueued ONLY when
the target room's effective ``route_to_discord`` is ``True``.

Project-close Discord thread cleanup inspects ``discord-presence``'s ``transport.sqlite``
``project_threads`` table and deletes any bound Discord threads directly via REST using
the same atomic ``BEGIN IMMEDIATE`` custody states as ``discord-presence``, so closing a
project removes its Discord thread even while the skill is disabled and without blocking
local project closure.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import sqlite3
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from ouroboros import projects_registry as registry
from ouroboros.contracts.chat_id_policy import is_a2a_chat_id, is_project_chat_id
from ouroboros.utils import append_jsonl, utc_now_iso

log = logging.getLogger(__name__)

ALERTS_DB_FILENAME = "discord_alerts.sqlite"
DISCORD_SKILL_NAME = "discord-presence"
DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_USER_AGENT = "DiscordBot (https://github.com/Faraclas/ouroboros, 0.5.0)"
_ALERT_SUMMARY_MAX_CHARS = 1200


class RouteToDiscordProjectNotFound(ValueError):
    """Raised when a project-scoped route_to_discord change targets a missing/inactive room."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> Any:
        return None


class _DiscordRestError(Exception):
    def __init__(self, status: int, detail: str = "") -> None:
        super().__init__(detail or f"Discord HTTP {status}")
        self.status = int(status)


def get_global_route_to_discord() -> bool:
    """Return the live global ``OUROBOROS_ROUTE_TO_DISCORD`` boolean."""
    from ouroboros.config import get_route_to_discord

    return get_route_to_discord()


def _broadcast_projects_changed(project_id: str = "", chat_id: Any = None) -> None:
    try:
        from supervisor.message_bus import try_get_bridge

        bridge = try_get_bridge()
        if bridge is not None:
            bridge.broadcast({"type": "projects_changed", "project_id": project_id, "chat_id": chat_id})
    except Exception:
        log.debug("projects_changed broadcast failed for route_to_discord", exc_info=True)


def set_all_active_projects_route_to_discord(drive_root: Any, enabled: bool) -> List[Dict[str, Any]]:
    """Atomically set ``route_to_discord`` on every active Project row."""
    flag = bool(enabled)
    updated: List[Dict[str, Any]] = []
    with registry._file_write_lock(registry._registry_path(drive_root)):
        data = registry._load(drive_root, strict=True)
        changed = False
        for entry in data["projects"]:
            if entry.get("lifecycle") != registry.PROJECT_ACTIVE:
                continue
            if entry.get("route_to_discord") is not flag:
                entry["route_to_discord"] = flag
                changed = True
            updated.append({
                "id": str(entry.get("id") or ""),
                "chat_id": entry.get("chat_id"),
                "name": str(entry.get("name") or entry.get("id") or ""),
                "route_to_discord": flag,
            })
        if changed:
            registry._save(drive_root, data)
    return updated


def set_route_to_discord(
    drive_root: Any,
    enabled: Any,
    *,
    project_id: str = "",
    broadcast: bool = True,
    persist_global: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Update global (Main + all active projects) or single-project ``route_to_discord``."""
    if type(enabled) is not bool:
        raise ValueError("'enabled' must be a boolean")
    pid = str(project_id or "").strip()
    if pid:
        canonical = registry.sanitize_project_id(pid)
        if not canonical or canonical != pid:
            raise ValueError(f"Invalid project_id: {project_id!r}")
        entry = registry.update_project(drive_root, canonical, route_to_discord=enabled)
        if entry is None:
            raise RouteToDiscordProjectNotFound(f"Project {canonical!r} is not active or does not exist.")
        if broadcast:
            _broadcast_projects_changed(entry["id"], entry.get("chat_id"))
        return {
            "enabled": enabled,
            "route_to_discord": enabled,
            "project_id": entry["id"],
            "project": entry,
        }
    value = "true" if enabled else "false"
    if persist_global is not None:
        persist_global(value)
    else:
        from ouroboros.config import load_settings, save_settings

        current = load_settings()
        current["OUROBOROS_ROUTE_TO_DISCORD"] = value
        save_settings(current)
        os.environ["OUROBOROS_ROUTE_TO_DISCORD"] = value
    updated = set_all_active_projects_route_to_discord(drive_root, enabled)
    if broadcast:
        _broadcast_projects_changed("", None)
    return {
        "enabled": enabled,
        "route_to_discord": enabled,
        "project_id": "",
        "updated_projects": [row["id"] for row in updated],
    }


def resolve_room_route_to_discord(
    drive_root: Any,
    *,
    chat_id: Any = None,
    project_id: str = "",
    task_id: str = "",
) -> Tuple[bool, str, str]:
    """Return ``(enabled, resolved_project_id, resolved_project_name)`` for a room or task."""
    pid = str(project_id or "").strip()
    if not pid and task_id:
        try:
            pid = registry.project_id_for_task(drive_root, str(task_id))
        except Exception:
            pid = ""
    cid: Optional[int] = None
    if chat_id not in (None, ""):
        try:
            cid = int(chat_id)
        except (TypeError, ValueError):
            cid = None
    row: Optional[Dict[str, Any]] = None
    if pid:
        row = registry.get_reserved_project(drive_root, pid)
    elif cid is not None and is_project_chat_id(cid):
        row = next(
            (item for item in registry.list_reserved_projects(drive_root) if int(item.get("chat_id") or 0) == cid),
            None,
        )
    if isinstance(row, dict):
        resolved_id = str(row.get("id") or "")
        resolved_name = str(row.get("name") or resolved_id)
        active = row.get("lifecycle") == registry.PROJECT_ACTIVE
        return (active and row.get("route_to_discord") is True), resolved_id, resolved_name
    if cid is not None and (cid <= 0 or is_a2a_chat_id(cid)):
        return False, "", ""
    return get_global_route_to_discord(), "", ""


# ---------------------------------------------------------------------------
# Durable /chat/discord-alerts outbox
# ---------------------------------------------------------------------------

def alerts_db_path(drive_root: Any) -> pathlib.Path:
    return pathlib.Path(drive_root) / "state" / ALERTS_DB_FILENAME


@contextmanager
def _connect_alerts_db(path: pathlib.Path, *, create: bool = True) -> Iterator[sqlite3.Connection]:
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        if create:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS discord_alerts (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    alert_id TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    project_id TEXT NOT NULL DEFAULT '',
                    project_name TEXT NOT NULL DEFAULT '',
                    chat_id INTEGER NOT NULL DEFAULT 0,
                    task_id TEXT NOT NULL DEFAULT '',
                    quiz_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    payload TEXT NOT NULL DEFAULT '{}',
                    acked_at TEXT
                )"""
            )
            conn.commit()
        yield conn
    finally:
        conn.close()


def _resolve_main_discord_destination(drive_root: Any) -> str:
    """Return an owner-confirmed Active Discord Place conversation_id for Main alerts, or ''."""
    try:
        from ouroboros.places import load_places

        places = [
            p for p in load_places(pathlib.Path(drive_root))
            if getattr(p, "connector", "") == DISCORD_SKILL_NAME
            and getattr(p, "provider", "") == "discord"
            and getattr(p, "state", "") == "active"
            and bool(getattr(p, "owner_accounts", ()))
            and str(getattr(p, "conversation_id", "") or "").strip()
        ]
        if not places:
            return ""
        # Prefer private 1:1 DM Place over guild channel when multiple are owner-confirmed Active.
        dm = next((p for p in places if "direct_message" in (getattr(p, "wakes", ()) or ())), None)
        chosen = dm or places[0]
        return str(chosen.conversation_id).strip()
    except Exception:
        return ""


def _row_to_alert(row: sqlite3.Row, *, main_destination: str = "") -> Dict[str, Any]:
    try:
        payload = json.loads(row["payload"]) if row["payload"] else {}
    except (TypeError, ValueError):
        payload = {}
    title_s = str(row["title"] or "")
    summary_s = str(row["summary"] or "")
    text_s = f"{title_s}\n{summary_s}".strip() if (title_s and summary_s) else (summary_s or title_s)
    pid = str(row["project_id"] or "")
    out: Dict[str, Any] = {
        "seq": int(row["seq"]),
        "alert_id": str(row["alert_id"]),
        "kind": str(row["kind"]),
        "created_at": str(row["created_at"]),
        "project_id": pid,
        "project_name": str(row["project_name"] or ""),
        "chat_id": int(row["chat_id"] or 0),
        "task_id": str(row["task_id"] or ""),
        "quiz_id": str(row["quiz_id"] or ""),
        "status": str(row["status"] or ""),
        "title": title_s,
        "summary": summary_s,
        "text": text_s,
        "payload": payload if isinstance(payload, dict) else {},
        "acked_at": row["acked_at"],
    }
    if not pid and main_destination:
        out["destination_channel_id"] = main_destination
    return out


def _clip(text: Any, limit: int = _ALERT_SUMMARY_MAX_CHARS) -> str:
    cleaned = str(text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def enqueue_discord_alert(
    drive_root: Any,
    *,
    alert_id: str,
    kind: str,
    chat_id: Any,
    project_id: str = "",
    task_id: str = "",
    quiz_id: str = "",
    status: str = "",
    title: str = "",
    summary: str = "",
    payload: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Persist one alert iff the target room's ``route_to_discord`` is ``True``."""
    aid = str(alert_id or "").strip()
    if not aid or not kind:
        return None
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return None
    if cid <= 0 or is_a2a_chat_id(cid):
        return None
    enabled, resolved_pid, resolved_pname = resolve_room_route_to_discord(
        drive_root, chat_id=cid, project_id=project_id, task_id=task_id,
    )
    if not enabled:
        return None
    main_dest = ""
    if not resolved_pid:
        main_dest = _resolve_main_discord_destination(drive_root)
        if not main_dest:
            return None
    created_at = utc_now_iso()
    encoded_payload = json.dumps(payload if isinstance(payload, dict) else {}, ensure_ascii=False, sort_keys=True)
    db_path = alerts_db_path(drive_root)
    with _connect_alerts_db(db_path, create=True) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """INSERT OR IGNORE INTO discord_alerts (
                alert_id, kind, created_at, project_id, project_name, chat_id,
                task_id, quiz_id, status, title, summary, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                aid, str(kind), created_at, resolved_pid, resolved_pname, cid,
                str(task_id or ""), str(quiz_id or ""), str(status or ""),
                _clip(title, 200), _clip(summary), encoded_payload,
            ),
        )
        conn.execute("DELETE FROM discord_alerts WHERE acked_at IS NOT NULL")
        conn.execute(
            "DELETE FROM discord_alerts WHERE seq NOT IN (SELECT seq FROM discord_alerts ORDER BY seq DESC LIMIT 200)"
        )
        conn.commit()
        if cur.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM discord_alerts WHERE alert_id = ?", (aid,)).fetchone()
        return _row_to_alert(row, main_destination=main_dest) if row is not None else None


def maybe_enqueue_blocking_quiz_alert(
    drive_root: Any,
    *,
    chat_id: Any,
    task_id: str,
    quiz_id: str,
    question: str,
    options: Any = None,
    stake: str = "",
    assumption: str = "",
    wait_for_answer: bool = False,
    project_id: str = "",
) -> Optional[Dict[str, Any]]:
    """Enqueue a Discord alert for a blocking ``escalate(wait_for_answer=True)`` quiz."""
    if wait_for_answer is not True:
        return None
    tid, qid = str(task_id or "").strip(), str(quiz_id or "").strip()
    if not tid or not qid:
        return None
    opt_list = list(options) if isinstance(options, list) else []
    opt_labels = [
        str(item.get("label") if isinstance(item, dict) else item).strip()
        for item in opt_list
        if str(item.get("label") if isinstance(item, dict) else item).strip()
    ]
    lines = [str(question or "").strip()]
    if opt_labels:
        lines.append("Options: " + " | ".join(f"{idx + 1}. {label}" for idx, label in enumerate(opt_labels)))
    return enqueue_discord_alert(
        drive_root,
        alert_id=f"quiz:{tid}:{qid}",
        kind="blocking_question",
        chat_id=chat_id,
        project_id=project_id,
        task_id=tid,
        quiz_id=qid,
        status="waiting",
        title="Input needed",
        summary="\n".join(line for line in lines if line),
        payload={
            "question": str(question or ""),
            "options": opt_list,
            "stake": str(stake or ""),
            "assumption": str(assumption or ""),
            "wait_for_answer": True,
        },
    )


_COMPLETED_STATUSES = frozenset({"completed", "done"})
_FAILED_STATUSES = frozenset({"failed", "error", "timeout", "budget_exhausted", "max_rounds"})


def maybe_enqueue_root_task_alert(
    drive_root: Any,
    task_id: str,
    *,
    task: Optional[Dict[str, Any]] = None,
    final_task_result: Optional[Dict[str, Any]] = None,
    task_done_event: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Enqueue a completion or failure Discord alert for a settled root task."""
    tid = str(task_id or "").strip()
    if not tid:
        return None
    from ouroboros.task_results import load_task_result, resolve_task_lineage

    stored = final_task_result if isinstance(final_task_result, dict) and final_task_result else (
        load_task_result(drive_root, tid) or {}
    )
    trow = task if isinstance(task, dict) else {}
    evt = task_done_event if isinstance(task_done_event, dict) else {}
    merged = {**trow, **stored}
    if not merged and not evt:
        return None
    lineage = resolve_task_lineage(
        tid,
        metadata=merged.get("metadata"),
        root_task_id=merged.get("root_task_id") or evt.get("root_task_id"),
        parent_task_id=merged.get("parent_task_id") or evt.get("parent_task_id"),
        delegation_role=merged.get("delegation_role"),
        original_task_id=merged.get("original_task_id"),
        timeout_retry_from=merged.get("timeout_retry_from"),
    )
    if not lineage.get("is_root_task"):
        return None
    if stored.get("wake_silent") is True or evt.get("wake_silent") is True or evt.get("quiet_effective") is True:
        return None
    task_type = str(evt.get("task_type") or merged.get("type") or "").strip().lower()
    meta = merged.get("metadata") if isinstance(merged.get("metadata"), dict) else {}
    if task_type == "presence" or str(meta.get("initiator") or "").strip().lower() == "presence":
        return None
    status = str(stored.get("status") or evt.get("status") or "").strip().lower()
    axes = stored.get("outcome_axes") or evt.get("outcome_axes") or {}
    if status in _COMPLETED_STATUSES:
        exec_outcome = str(axes.get("execution_outcome") or "").strip().lower() if isinstance(axes, dict) else ""
        kind = "task_failed" if exec_outcome in {"failed", "infra_failed"} else "task_completed"
    elif status in _FAILED_STATUSES:
        kind = "task_failed"
    else:
        return None
    bound_chat = registry.project_chat_for_task_tree(
        drive_root, tid,
        merged.get("parent_task_id") or evt.get("parent_task_id") or "",
        merged.get("root_task_id") or evt.get("root_task_id") or "",
    )
    chat_id = bound_chat or evt.get("chat_id") or stored.get("chat_id") or trow.get("chat_id")
    project_id = str(merged.get("project_id") or "").strip() or registry.project_id_for_task(drive_root, tid)
    title = registry.task_presentation_name(stored, trow)
    reason_code = str(stored.get("reason_code") or evt.get("reason_code") or "").strip()
    summary = str(stored.get("result") or stored.get("error") or reason_code or status).strip()
    return enqueue_discord_alert(
        drive_root,
        alert_id=f"task:{tid}:{kind}",
        kind=kind,
        chat_id=chat_id,
        project_id=project_id,
        task_id=tid,
        status=status,
        title=title,
        summary=summary,
        payload={
            "status": status,
            "reason_code": reason_code,
            "outcome_axes": axes if isinstance(axes, dict) else {},
        },
    )


def list_discord_alerts(
    drive_root: Any,
    *,
    after: int = 0,
    limit: int = 50,
    include_acked: bool = False,
) -> Dict[str, Any]:
    """Read durable Discord alerts strictly after ``after``."""
    cursor = max(0, int(after))
    capped = max(1, min(int(limit), 100))
    db_path = alerts_db_path(drive_root)
    if not db_path.is_file():
        return {"alerts": [], "after": cursor}
    with _connect_alerts_db(db_path, create=False) as conn:
        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='discord_alerts'"
        ).fetchone()
        if table is None:
            return {"alerts": [], "after": cursor}
        if include_acked:
            rows = conn.execute(
                "SELECT * FROM discord_alerts WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                (cursor, capped),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM discord_alerts WHERE seq > ? AND acked_at IS NULL ORDER BY seq ASC LIMIT ?",
                (cursor, capped),
            ).fetchall()
    main_dest = _resolve_main_discord_destination(drive_root)
    alerts = []
    for row in rows:
        item = _row_to_alert(row, main_destination=main_dest)
        if not item["project_id"] and not item.get("destination_channel_id"):
            continue
        alerts.append(item)
    return {"alerts": alerts, "after": alerts[-1]["seq"] if alerts else cursor}


def ack_discord_alerts(drive_root: Any, alert_ids: List[str]) -> List[str]:
    """Idempotently acknowledge durable Discord alerts by ``alert_id``."""
    cleaned = list(dict.fromkeys(str(item or "").strip() for item in (alert_ids or []) if str(item or "").strip()))
    if not cleaned:
        return []
    db_path = alerts_db_path(drive_root)
    if not db_path.is_file():
        return []
    now = utc_now_iso()
    placeholders = ",".join("?" for _ in cleaned)
    with _connect_alerts_db(db_path, create=False) as conn:
        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='discord_alerts'"
        ).fetchone()
        if table is None:
            return []
        conn.execute("BEGIN IMMEDIATE")
        existing = [
            str(row[0])
            for row in conn.execute(
                f"SELECT alert_id FROM discord_alerts WHERE alert_id IN ({placeholders})",
                cleaned,
            ).fetchall()
        ]
        if existing:
            conn.execute(
                f"UPDATE discord_alerts SET acked_at = ? WHERE alert_id IN ({placeholders}) AND acked_at IS NULL",
                [now, *cleaned],
            )
        conn.commit()
    return existing


# ---------------------------------------------------------------------------
# Disabled-skill fallback Discord thread cleanup on project close
# ---------------------------------------------------------------------------

def _discord_transport_db_path(drive_root: Any) -> pathlib.Path:
    from ouroboros.skill_loader import skill_state_dir_path

    return skill_state_dir_path(pathlib.Path(drive_root), DISCORD_SKILL_NAME) / "transport.sqlite"


def _discord_bot_token() -> str:
    try:
        from ouroboros.config import load_settings
        from ouroboros.settings_integrity import skill_settings

        settings = skill_settings(load_settings)
        return str(settings.get("DISCORD_BOT_TOKEN") or "").strip()
    except Exception:
        return ""


def _default_discord_rest_call(token: str) -> Callable[[str, str], Dict[str, Any]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def call(path: str, method: str = "GET") -> Dict[str, Any]:
        req = urllib.request.Request(
            DISCORD_API_BASE + path,
            headers={"Authorization": f"Bot {token}", "User-Agent": DISCORD_USER_AGENT},
            method=method,
        )
        try:
            with opener.open(req, timeout=15) as resp:
                if resp.status == 204:
                    return {}
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            raise _DiscordRestError(exc.code, f"Discord HTTP {exc.code}") from None
        except (OSError, ValueError) as exc:
            raise _DiscordRestError(0, f"Discord transport error: {type(exc).__name__}") from None

    return call


def _update_thread_row(
    db_path: pathlib.Path,
    project_id: str,
    incarnation: str,
    transform: Callable[[Optional[Dict[str, Any]]], Optional[Dict[str, Any]]],
) -> Optional[Dict[str, Any]]:
    conn = sqlite3.connect(str(db_path), timeout=10)
    try:
        conn.execute("BEGIN IMMEDIATE")
        rec = conn.execute(
            "SELECT body FROM project_threads WHERE project = ? AND incarnation = ?",
            (project_id, incarnation),
        ).fetchone()
        current = json.loads(rec[0]) if rec else None
        updated = transform(current)
        if updated is not None:
            conn.execute(
                "INSERT OR REPLACE INTO project_threads(project, incarnation, body) VALUES (?, ?, ?)",
                (project_id, incarnation, json.dumps(updated, sort_keys=True)),
            )
        conn.commit()
        return updated
    finally:
        conn.close()


def cleanup_project_discord_threads(
    drive_root: Any,
    project_id: str,
    *,
    incarnation: str = "",
    rest_call: Optional[Callable[[str, str], Dict[str, Any]]] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    """Delete bound Discord thread(s) for a closing/closed project from ``transport.sqlite``.

    Uses the same ``project_threads`` table and ``BEGIN IMMEDIATE`` custody states as
    ``discord-presence``, so it safely coordinates if the skill is enabled and completes
    immediately even when ``discord-presence`` is disabled. Never raises.
    """
    pid = registry.sanitize_project_id(project_id)
    if not pid:
        return {"status": "invalid_project_id", "cleaned": [], "errors": []}
    db_path = _discord_transport_db_path(drive_root)
    if not db_path.is_file():
        return {"status": "no_store", "cleaned": [], "errors": []}
    try:
        conn = sqlite3.connect(str(db_path), timeout=10)
        try:
            exists = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='project_threads'"
            ).fetchone()
            if exists is None:
                return {"status": "no_table", "cleaned": [], "errors": []}
            if incarnation:
                raw_rows = conn.execute(
                    "SELECT incarnation, body FROM project_threads WHERE project = ? AND incarnation = ?",
                    (pid, str(incarnation)),
                ).fetchall()
            else:
                raw_rows = conn.execute(
                    "SELECT incarnation, body FROM project_threads WHERE project = ?",
                    (pid,),
                ).fetchall()
        finally:
            conn.close()
    except Exception as exc:
        log.warning("Discord thread store read failed for project %s", pid, exc_info=True)
        return {"status": "store_error", "cleaned": [], "errors": [f"{type(exc).__name__}"]}

    candidates: List[Tuple[str, Dict[str, Any]]] = []
    for incarnation, body_text in raw_rows:
        try:
            row = json.loads(body_text)
        except (TypeError, ValueError):
            continue
        if not isinstance(row, dict):
            continue
        thread_id = str(row.get("thread_id") or "").strip()
        if not thread_id.isascii() or not thread_id.isdigit():
            continue
        if row.get("state") == "deleted":
            continue
        candidates.append((str(incarnation), row))

    if not candidates:
        return {"status": "no_threads", "cleaned": [], "errors": []}

    if rest_call is None:
        bot_token = token if token is not None else _discord_bot_token()
        if not bot_token:
            for incarnation, _row in candidates:
                try:
                    _update_thread_row(
                        db_path, pid, incarnation,
                        lambda cur: None if (cur is None or cur.get("state") == "deleted")
                        else {**cur, "state": "cleanup_pending", "error": "DISCORD_BOT_TOKEN not configured"},
                    )
                except Exception:
                    log.debug("Could not mark cleanup_pending for %s/%s", pid, incarnation, exc_info=True)
            return {"status": "missing_token", "cleaned": [], "errors": ["DISCORD_BOT_TOKEN not configured"]}
        rest_call = _default_discord_rest_call(bot_token)

    cleaned: List[str] = []
    errors: List[str] = []
    for incarnation, row in candidates:
        thread_id = str(row.get("thread_id") or "").strip()
        parent_id = str(row.get("parent") or "").strip()
        try:
            try:
                info = rest_call(f"/channels/{thread_id}", "GET")
            except _DiscordRestError as exc:
                if exc.status == 404:
                    _update_thread_row(
                        db_path, pid, incarnation,
                        lambda cur: None if cur is None else {**cur, "state": "deleted", "error": ""},
                    )
                    cleaned.append(thread_id)
                    continue
                _update_thread_row(
                    db_path, pid, incarnation,
                    lambda cur, e=str(exc): None if (cur is None or cur.get("state") == "deleted")
                    else {**cur, "error": e},
                )
                errors.append(f"{thread_id}: {exc}")
                continue

            if (
                not isinstance(info, dict)
                or str(info.get("id", "")) != thread_id
                or info.get("type") != 11
                or (parent_id and str(info.get("parent_id", "")) != parent_id)
            ):
                errors.append(f"{thread_id}: thread metadata mismatch; deletion withheld")
                continue

            claimed: List[bool] = []

            def _claim(cur: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
                if cur is None or cur.get("state") in ("delete_unknown", "deleted"):
                    return cur
                claimed.append(True)
                return {**cur, "state": "delete_unknown"}

            _update_thread_row(db_path, pid, incarnation, _claim)
            if not claimed:
                continue

            try:
                rest_call(f"/channels/{thread_id}", "DELETE")
            except _DiscordRestError as exc:
                if exc.status == 404:
                    _update_thread_row(
                        db_path, pid, incarnation,
                        lambda cur: None if cur is None else {**cur, "state": "deleted", "error": ""},
                    )
                    cleaned.append(thread_id)
                elif exc.status in (400, 401, 403):
                    _update_thread_row(
                        db_path, pid, incarnation,
                        lambda cur, e=str(exc): None if (cur is None or cur.get("state") == "deleted")
                        else {**cur, "state": "cleanup_pending", "error": e},
                    )
                    errors.append(f"{thread_id}: {exc}")
                else:
                    _update_thread_row(
                        db_path, pid, incarnation,
                        lambda cur, e=str(exc): None if (cur is None or cur.get("state") == "deleted")
                        else {**cur, "state": "delete_unknown", "error": e},
                    )
                    errors.append(f"{thread_id}: {exc}")
            else:
                _update_thread_row(
                    db_path, pid, incarnation,
                    lambda cur: None if cur is None else {**cur, "state": "deleted", "error": ""},
                )
                cleaned.append(thread_id)
        except Exception as exc:
            errors.append(f"{thread_id}: {type(exc).__name__}")
            log.warning("Discord thread cleanup failed for %s/%s", pid, thread_id, exc_info=True)

    outcome = {"status": "ok" if not errors else "partial", "cleaned": cleaned, "errors": errors}
    try:
        append_jsonl(
            pathlib.Path(drive_root) / "logs" / "events.jsonl",
            {
                "ts": utc_now_iso(),
                "type": "project_discord_thread_cleanup",
                "project_id": pid,
                "status": outcome["status"],
                "cleaned_count": len(cleaned),
                "error_count": len(errors),
            },
        )
    except Exception:
        log.debug("Could not audit project_discord_thread_cleanup for %s", pid, exc_info=True)
    return outcome


def trigger_project_discord_thread_cleanup_async(
    drive_root: Any, project_id: str, *, incarnation: str = "",
) -> bool:
    """Spawn non-blocking background cleanup if ``discord-presence`` has a local thread DB."""
    try:
        if not _discord_transport_db_path(drive_root).is_file():
            return False
        root_copy = pathlib.Path(drive_root)
        pid = str(project_id or "")
        inc = str(incarnation or "")

        def _worker() -> None:
            try:
                cleanup_project_discord_threads(root_copy, pid, incarnation=inc)
            except Exception:
                log.warning("Background Discord thread cleanup failed for %s", pid, exc_info=True)

        threading.Thread(
            target=_worker,
            name=f"discord-thread-cleanup-{pid}",
            daemon=True,
        ).start()
        return True
    except Exception:
        log.debug("Failed to schedule Discord thread cleanup for %s", project_id, exc_info=True)
        return False


__all__ = [
    "ALERTS_DB_FILENAME",
    "RouteToDiscordProjectNotFound",
    "ack_discord_alerts",
    "alerts_db_path",
    "cleanup_project_discord_threads",
    "enqueue_discord_alert",
    "get_global_route_to_discord",
    "list_discord_alerts",
    "maybe_enqueue_blocking_quiz_alert",
    "maybe_enqueue_root_task_alert",
    "resolve_room_route_to_discord",
    "set_all_active_projects_route_to_discord",
    "set_route_to_discord",
    "trigger_project_discord_thread_cleanup_async",
]
