"""Read surviving dialogue without reconstructing the Project registry."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Callable, Optional

from ouroboros import dialogue_store as ds, store
from ouroboros.contracts.chat_id_policy import WEB_UI_CHAT_ID

PROJECT_REGISTRY_UNAVAILABLE = "project_registry_unavailable"
_SCAN_ROWS = 128
_PAGE_ROWS = 24
_BODY_BYTES = 16_384
_CURSOR = re.compile(r"archive-v1\.([a-f0-9]{20})\.(0|[1-9][0-9]{0,18})")
_ROOM = re.compile(r"(?:main|[1-9][0-9]{0,18})")


class ProjectRegistryUnavailable(store.StoreError):
    """Ordinary history cannot partition Main and Project rows safely."""


class ArchiveCursorError(ValueError):
    """Malformed cursor, or an archive cursor bound to a different store."""

    def __init__(self, *, changed: bool = False):
        self.reason = "archive_cursor_changed" if changed else "archive_cursor_invalid"
        self.status = 409 if changed else 400
        super().__init__(self.reason)


class ArchiveRoomUnknown(ValueError):
    """The request names no positively evidenced historical room."""


def registry_reservations(root: Path) -> Optional[set[int]]:
    """Use exactly the same strict identity decision for the normal and fallback readers."""
    from ouroboros.projects_registry import RegistryUnavailableError, reserved_project_chat_ids

    try:
        return reserved_project_chat_ids(root, strict=True)
    except store.StoreMigrating:
        raise
    except RegistryUnavailableError as exc:
        if exc.kind == 'history_import_pending':
            raise store.StoreMigrating(str(exc)) from exc
        return None
    except (OSError, ValueError, store.StoreError):
        return None


def _generation(root: Path) -> str:
    from supervisor.state_initialization import read_witness

    status, witness = read_witness(root)
    if status == "missing":  # legacy profile; tie the cursor to the existing store below
        return "legacy"
    if status == "ok" and witness["phase"] == "complete":
        return str(witness["initialization_id"])
    raise store.StoreError("Archive profile initialization is unconfirmed")


def _read_page(conn, chat_id: int, position: int, floor: int,
               project_message: Callable[[dict], Optional[dict]]) -> tuple[list[dict], int, bool, bool]:
    candidates = conn.execute(
        "SELECT seq, CASE WHEN length(CAST(body AS BLOB)) <= ? THEN body END AS body "
        "FROM dialogue INDEXED BY dialogue_room WHERE stream='chat' AND chat_id=? AND seq >= ? AND seq < ? "
        "ORDER BY seq DESC LIMIT ?",
        (_BODY_BYTES, chat_id, floor, position, _SCAN_ROWS + 1),
    )
    messages = []
    omitted = False
    for seen, candidate in enumerate(candidates):
        if seen == _SCAN_ROWS or len(messages) == _PAGE_ROWS:
            return messages[::-1], position, True, omitted
        position, body = candidate["seq"], candidate["body"]
        if body is None:
            omitted = True
            continue
        try:
            row = json.loads(body)
            message = project_message(row) if isinstance(row, dict) else None
        except (ValueError, RecursionError):
            omitted = True
            continue
        if message is not None:
            messages.append(message)
        else:
            omitted = True
    return messages[::-1], position, False, omitted


def archive_page(root: Path, room: str = "main", cursor: Optional[str] = None) -> dict:
    if registry_reservations(root) is not None:
        return {"state": "not_needed"}
    token = _CURSOR.fullmatch(cursor) if cursor is not None and len(cursor) <= 64 else None
    if cursor is not None and token is None:
        raise ArchiveCursorError()
    if len(room) > 19 or not _ROOM.fullmatch(room):
        raise ArchiveRoomUnknown()
    generation = _generation(root)
    target = ds.path(root)
    identity = store.file_identity(target)
    if identity is None:
        raise store.StoreLost("Saved dialogue is not prepared for reading")
    from ouroboros.room_archive_evidence import archive_evidence, files_unchanged, stage_files

    # All filesystem evidence is read before the SQL read transaction opens, and its stat stamp is re-checked
    # after it closes, so the snapshot never spans filesystem I/O and a source edited meanwhile is a changed view.
    staged = stage_files(root)
    with ds.transaction(root, write=False, existing_only=True) as conn:
        if ds._meta(conn, "cutover") is None:
            raise store.StoreMigrating("Saved dialogue import is not prepared for reading")
        stream = conn.execute("SELECT next_seq FROM streams WHERE stream='chat'").fetchone()
        if stream is None:
            raise store.StoreLost("Saved dialogue has no chat coordinates")
        end = stream[0]
        created = ds._meta(conn, "created_at")
        projects, limits, project_message = archive_evidence(root, conn, staged)
        rooms = [{"room": "main", "chat_id": WEB_UI_CHAT_ID, "name": "Main"}, *projects]
        selected = next((entry for entry in rooms if entry["room"] == room), None)
        if selected is None:
            if token is not None:
                raise ArchiveCursorError(changed=True)
            raise ArchiveRoomUnknown()
        # A change of historical placement evidence invalidates a page chain even
        # when SQLite's file identity and the selected room's label haven't changed.
        view = hashlib.sha256(repr((identity, generation, created, selected, project_message.fingerprint)).encode()).hexdigest()[:20]
        if token is not None and token[1] != view:
            raise ArchiveCursorError(changed=True)
        before = int(token[2]) if token is not None else end
        if before > end:
            raise ArchiveCursorError()
        # Same pending-segment frontier as ordinary history, in this snapshot.
        pending = conn.execute(
            "SELECT base + size FROM import_ledger INDEXED BY ledger_state "
            "WHERE stream='chat' AND state='pending' ORDER BY base DESC LIMIT 1"
        ).fetchone()
        floor = pending[0] if pending else 0
        if token is not None and before <= floor and floor:
            raise store.StoreMigrating("Older saved dialogue is still importing")
        messages, position, more, omitted = _read_page(
            conn, selected["chat_id"], before, floor, lambda row: project_message(selected, row),
        )
    if (store.file_identity(target) != identity or _generation(root) != generation
            or not files_unchanged(root, staged)):
        raise ArchiveCursorError(changed=True)
    if registry_reservations(root) is not None:
        return {"state": "not_needed"}
    if omitted:
        limits.append("rows_omitted")
    if floor and not more:
        limits.append("importing")
    has_more = more or bool(floor)
    return {"state": "available", "complete": False, "room": room, "rooms": rooms,
            "messages": messages, "has_more": has_more,
            "next_cursor": f"archive-v1.{view}.{position if more else floor}" if has_more else None,
            "limits": limits}
