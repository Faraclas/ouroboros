"""Prove first use from the existing dialogue store without creating or importing it.

Only Project-produced notices/appearances and possible non-Main web ingress
count. A workspace task's project_id or an ordinary Discord chat is not a room.
"""
from __future__ import annotations

import os
import pathlib
import sqlite3
from typing import Any, Optional

from ouroboros import dialogue_store as ds, store
from ouroboros.contracts.chat_id_policy import WEB_UI_CHAT_ID
from ouroboros.installation_stop import confirm_absent


class ProjectHistoryImportPending(RuntimeError):
    """Absence of retained Project history cannot currently be established."""


def _pending_files(root: pathlib.Path, conn: Optional[sqlite3.Connection] = None) -> bool:
    # Follow dialogue_import's plan: a changed archive directory needs checking
    # against the imported sizes, not blanket rejection of every old segment.
    chat = root / ds.LIVE_REL['chat']
    try:
        if chat.stat().st_size:
            return True
    except FileNotFoundError:
        confirm_absent(chat)
    archive = root / 'archive'
    try:
        st = archive.stat()
        if conn is not None and ds._meta(conn, 'archive_stamp') == [st.st_ino, st.st_mtime_ns]:
            return False
        with os.scandir(archive) as entries:
            for entry in entries:
                if not entry.name.startswith('chat_') or not entry.name.endswith('.jsonl') or not entry.is_file():
                    continue
                imported = conn is not None and conn.execute(
                    "SELECT size FROM import_ledger WHERE stream='chat' AND name=? AND state='done'",
                    (entry.name,),
                ).fetchone()
                try:
                    if not imported or imported[0] != entry.stat().st_size:
                        return True
                except FileNotFoundError:
                    return True  # changing under the listing: not accounted for
    except FileNotFoundError:
        confirm_absent(archive)
    return False


def _possible_project_ingress(conn: Any, root: pathlib.Path) -> bool:
    from ouroboros.card_store import late_press_ref
    from ouroboros.owner_quiz import late_answer_ref
    from supervisor.state import control_in_copy

    # Let SQLite pick ``dialogue_web_inbound`` (O(1) over non-web traffic) when present,
    # and fall back naturally to ``dialogue_inbound`` on pre-upgrade stores without DDL.
    rows = conn.execute(
        "SELECT chat_id, json_extract(body,'$.late_answer.task_id'), json_extract(body,'$.late_answer.quiz_id'), "
        "json_extract(body,'$.card_press.task_id'), json_extract(body,'$.card_press.card_id'), "
        "json_extract(body,'$.card_press.request_id') FROM dialogue "
        "WHERE stream='chat' AND direction='in' AND chat_id>? AND json_extract(body,'$.source')='web'",
        (WEB_UI_CHAT_ID,),
    )
    owner_chats = None
    for cid, tid, quiz, press_tid, card, req in rows:
        answer = (isinstance(tid, str) and isinstance(quiz, str)
                  and late_answer_ref({'task_id': tid, 'quiz_id': quiz}))
        press = (isinstance(press_tid, str) and isinstance(card, str) and isinstance(req, str)
                 and late_press_ref({'task_id': press_tid, 'card_id': card, 'request_id': req}))
        if not (answer or press):
            return True
        if owner_chats is None:
            facts = (control_in_copy(root / 'state/state.json', k) for k in ('owner_chat_id', 'owner_external_chat_id'))
            owner_chats = {v for known, v in facts if known and type(v) is int}
        if cid not in owner_chats:
            return True
    return False


def could_lack_project_history(drive_root: Any) -> bool:
    root = pathlib.Path(drive_root)
    target = ds.path(root)
    try:
        identity = store.file_identity(target)
        if identity is None:
            confirm_absent(target)
            if _pending_files(root):
                raise ProjectHistoryImportPending('Saved chat files have not been imported')
            confirm_absent(target)
            return True
        with ds.transaction(root, write=False, existing_only=True) as conn:
            if conn.execute("SELECT 1 FROM dialogue INDEXED BY dialogue_kind WHERE stream='chat' AND kind IN "
                            "('project_started','project_handoff','project_completion_summary','project_closure') LIMIT 1").fetchone():
                return False
            if (conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='room_appearances'").fetchone() and
                    conn.execute("SELECT 1 FROM room_appearances WHERE key GLOB 'room:*' LIMIT 1").fetchone()):
                return False
            if ds._meta(conn, 'cutover') is None:
                raise ProjectHistoryImportPending('Chat import has unconfirmed segments')
            unfinished = conn.execute(
                "SELECT state FROM import_ledger INDEXED BY ledger_state WHERE stream='chat' "
                "AND state IN ('mismatch', 'pending') ORDER BY state LIMIT 1"
            ).fetchone()
            if unfinished:
                if unfinished[0] == 'pending':
                    raise ProjectHistoryImportPending('Chat import has unconfirmed segments')
                return False
            if _pending_files(root, conn):
                raise ProjectHistoryImportPending('Chat import has unconfirmed segments')
            return not _possible_project_ingress(conn, root) and store.file_identity(target) == identity
    except store.StoreMigrating as exc:
        raise ProjectHistoryImportPending('Dialogue history is still importing') from exc
    except (store.StoreError, OSError, sqlite3.Error, ValueError):
        return False  # Unreadable evidence is not a progressing import or confirmed first use.
