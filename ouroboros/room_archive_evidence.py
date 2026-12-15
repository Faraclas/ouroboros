"""Source-backed historical Project room discovery and row placement for the read-only archive (#4149).

When strict Project registry reservations are unavailable, ordinary history refuses rather than guessing
which positive chat ids belong to Projects or resurrecting tombstoned rooms. ``archive_evidence`` owns the
read-only evidence pass consumed by ``room_archive.archive_page``:

1. Room discovery: combines four bounded, non-mutating sources — raw ``state/projects.json``, non-revoked
   ``state/projects.json.committed`` and ``state/projects.json.staged`` rows (field-by-field, any lifecycle),
   raw ``state/project_task_bindings.json`` entries, Main's newest pinned host notices
   (``project_started``, ``project_handoff``, ``project_completion_summary``), and registry-authored
   ``projects/<id>/.project.json`` markers for active/claimed rooms. Any tombstone, duplicate id,
   malformed lifecycle/address, competing chat claim, or unreadable-identity chat reservation withholds
   the affected identity or chat without touching uncontradicted neighbours. Non-derived chat claims
   under a truncated notice/shelf window are withheld and disclosed as ``rooms_withheld_unverified``.
2. Row placement: admits only rows with an exact stored integer ``chat_id`` outside hidden, A2A, Presence,
   place and private-contact partitions, restricted to plain owner words, fixed room notices (excluding
   ``project_question_pointer``), plain conversation speech of tasks placed by a readable binding into a
   recognized room. Cross-chat moves are never inferred. Untasked or unbound outbound replies, subagent/card rows,
   quizzes, answers, media, links and cards stay unshown (``placement_unproven``).

Nothing here writes files, creates or cuts over ``state/dialog.sqlite``, grants read credit, or promotes
historical evidence into live registry or execution authority.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import os
import pathlib
import re
import sqlite3
from collections.abc import Mapping
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Set, Tuple

from ouroboros import dialogue_store as ds
from ouroboros import utils
from ouroboros.contracts.chat_id_policy import HIDDEN_CHAT_ID, WEB_UI_CHAT_ID, is_a2a_chat_id, project_chat_id
from ouroboros.project_facts import sanitize_project_id
from ouroboros.store import StoreError

MAIN = "main"
_EVIDENCE_ROWS = 200
_STORES = 2000
_READ_BYTES = 512 * 1024
_PRELUDE_SHARE = 4
_NAME_MAX = 80
_TASK_KEYS = ("task_id", "parent_task_id", "root_task_id", "subagent_task_id")
_HOST_PINNED_NOTICES = frozenset({"project_started", "project_handoff", "project_completion_summary"})
_FINAL_DELIVERY_RE = re.compile(r"final:[^:]+:[^:]+")
_AT_SEQS = "FROM dialogue WHERE stream='chat' AND seq IN (SELECT value FROM json_each(?))"
_NOTICE_FIELDS = (
    "chat_id", "role", "type", "project_id", "project_name", "presence_contact",
    "place_origin", "presence_provenance", "presence", "source", "quiz", "task_id",
)
_JSON_FIELD = (
    "CASE type WHEN 'object' THEN json(value) WHEN 'array' THEN json(value) "
    "WHEN 'true' THEN json('true') WHEN 'false' THEN json('false') ELSE atom END"
)


class _Evidence(NamedTuple):
    claims: List[Tuple[str, int, str, str]]
    refused: Set[str]
    contested: Set[int]


class _StagedFiles(NamedTuple):
    bindings: Optional[Dict[str, Any]]
    registry: _Evidence
    stores: Dict[str, int]
    stores_truncated: bool
    markers: Dict[str, Any]
    stamp: Tuple[Any, ...]


def _unique_json_object(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON member: {key}")
        result[key] = value
    return result


def _project_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and sanitize_project_id(value) == value


def _written(row: Mapping[str, Any]) -> Optional[int]:
    chat = row.get("chat_id")
    return chat if type(chat) is int else None


def _kind(row: Mapping[str, Any]) -> Tuple[bool, Optional[str]]:
    kind = row.get("type")
    if kind is None or kind == "":
        return True, None
    return (True, kind) if isinstance(kind, str) else (False, None)


def _foreign(row: Mapping[str, Any]) -> bool:
    from ouroboros.dialogue_provenance import row_provenance
    from ouroboros.presence_owner_contact import private_main_row

    quiz = row.get("quiz")
    return bool(
        row.get("presence_contact")
        or row.get("place_origin")
        or (isinstance(quiz, Mapping) and quiz.get("presence_contact"))
        or private_main_row(dict(row))
        or row_provenance(row) == "place"
    )


def _plain_conversation_counts(row: Mapping[str, Any]) -> bool:
    from ouroboros.subagent_messages import is_task_card_message

    if row.get("direction") == "in":
        return True
    if is_task_card_message(row):
        return False
    if row.get("direction") == "system" or row.get("role") == "system":
        return bool(_FINAL_DELIVERY_RE.fullmatch(str(row.get("delivery_id") or "")))
    return row.get("direction") == "out" and str(row.get("text") or "").strip() not in ("", "\u200b")


def _probe_seqs(conn: sqlite3.Connection, keys: List[Tuple[str, Any]], *, limit: int) -> List[int]:
    values: Dict[str, list] = {}
    for column, value in dict.fromkeys(keys):
        if value is not None or column == "chat_id":
            values.setdefault(column, []).append(value)
    found: Set[int] = set()
    bounds = (ds._bound(None), 0, limit)
    try:
        for column, listed in values.items() if limit > 0 else ():
            select = (
                f"SELECT json_group_array(seq) FROM (SELECT seq FROM dialogue "
                f"INDEXED BY {ds._PROBE_INDEX[column]} WHERE stream='chat' AND {column} "
            )
            tail = " AND seq<? AND seq>=? ORDER BY seq DESC LIMIT ?)"
            if None in listed:
                found.update(json.loads(conn.execute(select + "IS NULL" + tail, bounds).fetchone()[0]))
            non_null = [v for v in listed if v is not None]
            if non_null:
                found.update(json.loads(conn.execute(
                    select + "IN (SELECT +value FROM json_each(?))" + tail,
                    (json.dumps(non_null), *bounds),
                ).fetchone()[0]))
    except sqlite3.Error as exc:
        raise ds._typed(exc) from exc
    return sorted(found, reverse=True)[:limit]


def _notice_rows(conn: sqlite3.Connection, seqs: List[int], *, allowance: int) -> Iterator[Dict[str, Any]]:
    if not seqs:
        return
    marks = ",".join("?" for _ in _NOTICE_FIELDS)
    values = (
        f"CASE WHEN key='quiz' AND type='object' THEN (SELECT json_group_object(key, {_JSON_FIELD}) FROM ("
        "SELECT key, type, value, atom FROM json_each(notice.value) WHERE key='presence_contact' ORDER BY id"
        ")) ELSE notice.value END"
    )
    sql = (
        f"SELECT CAST((SELECT json_group_object(key, {_JSON_FIELD}) FROM ("
        f"SELECT key, type, {values} AS value, atom FROM json_each(dialogue.body) AS notice "
        f"WHERE key IN ({marks}) ORDER BY id)) AS BLOB) {_AT_SEQS} ORDER BY seq DESC"
    )
    remaining = allowance
    try:
        rows = conn.execute(sql, (*_NOTICE_FIELDS, json.dumps(seqs))).fetchall()
    except sqlite3.Error as exc:
        raise ds._typed(exc) from exc
    for (body,) in rows:
        remaining -= len(body)
        if remaining < 0:
            raise StoreError("saved-room discovery metadata exceeds its read allowance")
        yield ds.decode(body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else str(body))


def _scan_registry_rows(rows: Any, found: _Evidence) -> None:
    from ouroboros.projects_registry import PROJECT_ACTIVE, PROJECT_LIFECYCLES, PROJECT_TOMBSTONED

    if not isinstance(rows, list):
        return
    seen: Set[str] = set()
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        pid = raw.get("id")
        chat = raw.get("chat_id", project_chat_id(pid) if _project_id(pid) else None)
        exact = type(chat) is int and chat > 0
        if not _project_id(pid):
            if exact:
                found.contested.add(chat)
            continue
        lifecycle = raw.get("lifecycle", PROJECT_ACTIVE)
        known = isinstance(lifecycle, str) and lifecycle in PROJECT_LIFECYCLES
        if pid in seen or not exact or not known or lifecycle == PROJECT_TOMBSTONED:
            found.refused.add(pid)
        seen.add(pid)
        if exact:
            found.claims.append((pid, chat, "registry", raw.get("name") if isinstance(raw.get("name"), str) else ""))


def _read_json_doc(path: pathlib.Path) -> Optional[Dict[str, Any]]:
    try:
        with path.open(encoding="utf-8") as handle:
            data = json.load(handle, object_pairs_hook=_unique_json_object)
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _registry_evidence(root: pathlib.Path) -> _Evidence:
    found = _Evidence([], set(), set())
    state_dir = root / "state"
    primary = _read_json_doc(state_dir / "projects.json")
    if primary is not None:
        _scan_registry_rows(primary.get("projects"), found)
    for envelope_name in ("projects.json.committed", "projects.json.staged"):
        envelope = _read_json_doc(state_dir / envelope_name)
        if not envelope or envelope.get('status') not in ('staged', 'certified'):
            continue
        # The producer stores the exact serialized registry, not a nested JSON object.
        raw = envelope.get('payload')
        if not isinstance(raw, str):
            continue
        try:
            payload = json.loads(raw, object_pairs_hook=_unique_json_object)
        except (ValueError, RecursionError):
            continue
        if isinstance(payload, dict):
            _scan_registry_rows(payload.get('projects'), found)
    return found


def _bindings(root: pathlib.Path) -> Optional[Dict[str, Any]]:
    target = root / "state" / "project_task_bindings.json"
    try:
        with target.open(encoding="utf-8") as handle:
            data = json.load(handle, object_pairs_hook=_unique_json_object)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("bindings"), dict):
        return None
    return dict(data["bindings"])


def _binding_target(row: Any) -> Optional[Tuple[str, int]]:
    if (not isinstance(row, dict) or not _project_id(row.get("project_id"))
            or type(row.get("project_chat_id")) is not int or row["project_chat_id"] <= 0):
        return None
    return row["project_id"], row["project_chat_id"]


def _binding_evidence(bindings: Optional[Dict[str, Any]], found: _Evidence) -> Set[str]:
    bound: Set[str] = set()
    for row in (bindings or {}).values():
        if not isinstance(row, dict):
            continue
        if target := _binding_target(row):
            found.claims.append((*target, "binding", ""))
            bound.add(target[0])
        elif _project_id(row.get("project_id")):
            found.refused.add(row["project_id"])
        elif type(row.get("project_chat_id")) is int and row["project_chat_id"] > 0:
            found.contested.add(row["project_chat_id"])
    return bound


def _store_candidates(root: pathlib.Path) -> Tuple[Dict[str, int], bool]:
    found: Dict[str, int] = {}
    try:
        with os.scandir(root / "projects") as entries:
            for entry in itertools.islice(entries, _STORES):
                if not _project_id(entry.name):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        found[entry.name] = project_chat_id(entry.name)
                except OSError:
                    continue
            return found, next(entries, None) is not None
    except FileNotFoundError:
        return found, False
    except OSError:
        return found, True


def _stat_stamp(paths: List[pathlib.Path]) -> Tuple[Any, ...]:
    stamp: List[Any] = []
    for path in paths:
        try:
            stamp.append(utils.file_identity(path.stat()))
        except OSError:
            stamp.append(None)
    return tuple(stamp)


def _stamped_paths(root: pathlib.Path, stores: Dict[str, int]) -> List[pathlib.Path]:
    from ouroboros.projects_registry import _PROJECT_MARKER_NAME

    state = root / "state"
    return [
        state / "projects.json", state / "projects.json.committed", state / "projects.json.staged",
        state / "project_task_bindings.json", root / "projects",
        *(root / "projects" / pid / _PROJECT_MARKER_NAME for pid in stores),
    ]


def stage_files(root: Any) -> _StagedFiles:
    # Read every filesystem fact the evidence pass needs BEFORE any dialogue snapshot opens, so the SQL read
    # transaction never spans filesystem I/O. The stat stamp precedes the reads: ``files_unchanged`` after
    # the snapshot shows no staged source was replaced or edited anywhere in the reads+snapshot window.
    root = pathlib.Path(root)
    stores, stores_truncated = _store_candidates(root)
    stamp = _stat_stamp(_stamped_paths(root, stores))
    bindings = _bindings(root)
    registry = _registry_evidence(root)
    from ouroboros.projects_registry import _PROJECT_MARKER_NAME

    markers: Dict[str, Any] = {}
    for pid in stores:
        marker_path = root / "projects" / pid / _PROJECT_MARKER_NAME
        try:
            markers[pid] = utils.json_snapshot(marker_path) if marker_path.is_file() else None
        except OSError:
            continue
    return _StagedFiles(bindings, registry, stores, stores_truncated, markers, stamp)


def files_unchanged(root: Any, staged: _StagedFiles) -> bool:
    root = pathlib.Path(root)
    stores, truncated = _store_candidates(root)
    return ((stores, truncated) == (staged.stores, staged.stores_truncated)
            and _stat_stamp(_stamped_paths(root, staged.stores)) == staged.stamp)


def _recognized_rooms(
    conn: sqlite3.Connection, root: pathlib.Path, files: _StagedFiles, *, read_bytes: int = _READ_BYTES,
) -> Tuple[List[Dict[str, Any]], int]:
    claims = list(files.registry.claims)
    refused = set(files.registry.refused)
    contested = set(files.registry.contested)
    bound = _binding_evidence(files.bindings, _Evidence(claims, refused, contested))

    kinds = [("kind", kind) for kind in sorted(_HOST_PINNED_NOTICES)]
    probed = _probe_seqs(conn, kinds, limit=_EVIDENCE_ROWS + 1)
    notices_truncated = len(probed) > _EVIDENCE_ROWS
    for row in _notice_rows(conn, probed[:_EVIDENCE_ROWS], allowance=max(1, read_bytes // _PRELUDE_SHARE)):
        kind = _kind(row)[1]
        if (_written(row) == WEB_UI_CHAT_ID and row.get("role") == "system" and kind in _HOST_PINNED_NOTICES
                and _project_id(row.get("project_id")) and not _foreign(row)):
            claims.append((
                row["project_id"], project_chat_id(row["project_id"]), "main_record",
                row.get("project_name") if isinstance(row.get("project_name"), str) else "",
            ))

    stores = files.stores
    claimed_ids = {pid for pid, _, _, _ in claims}
    claimed_chats = {chat for _, chat, _, _ in claims}
    candidates = json.dumps(sorted(claimed_chats | set(stores.values())))
    try:
        activity = dict(conn.execute(
            "SELECT chat_id, activity_at FROM rooms WHERE chat_id IN (SELECT value FROM json_each(?))",
            (candidates,),
        ).fetchall())
    except sqlite3.Error as exc:
        raise ds._typed(exc) from exc

    for pid, chat in stores.items():
        if chat not in activity and chat not in claimed_chats and pid not in claimed_ids:
            continue
        marker = files.markers.get(pid)
        if isinstance(marker, dict) and marker.get("id") == pid:
            marker_name = marker.get("name") if isinstance(marker.get("name"), str) else ""
            claims.append((pid, chat, "marker", marker_name))

    chats_of: Dict[str, Set[int]] = {}
    owners: Dict[int, Set[str]] = {}
    names: Dict[str, Dict[str, str]] = {}
    for pid, chat, kind, name in claims:
        chats_of.setdefault(pid, set()).add(chat)
        owners.setdefault(chat, set()).add(pid)
        names.setdefault(pid, {}).setdefault(kind, " ".join(name.split()))

    found: List[Dict[str, Any]] = []
    withheld = 0
    bounded = notices_truncated or files.stores_truncated
    for pid, chats in chats_of.items():
        chat = next(iter(chats))
        if (pid in refused or len(chats) != 1 or owners[chat] != {pid} or chat in contested
                or chat in (WEB_UI_CHAT_ID, HIDDEN_CHAT_ID) or is_a2a_chat_id(chat) or chat <= 0
                or (chat not in activity and pid not in bound)):
            continue
        if bounded and chat != project_chat_id(pid):
            withheld += 1
            continue
        said = names[pid]
        label = next((said[kind] for kind in ("registry", "marker", "main_record") if said.get(kind)), pid)
        found.append({
            "room": str(chat),
            "chat_id": chat,
            "project_id": pid,
            "name": label if len(label) <= _NAME_MAX else label[:_NAME_MAX - 1].rstrip() + "…",
            "evidence": sorted(said),
        })
    found.sort(key=lambda room: (room["name"].casefold(), room["project_id"]))
    found.sort(key=lambda room: str(activity.get(room["chat_id"]) or ""), reverse=True)
    return found, withheld


def _view(*facts: Any) -> str:
    return hashlib.sha256(json.dumps(facts, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:32]


def _format_archive_message(row: Mapping[str, Any]) -> Optional[Dict[str, str]]:
    from ouroboros.utils import strip_markdown

    direction = str(row.get("direction") or "").lower()
    role = (
        "system" if row.get("role") == "system"
        else {"in": "user", "out": "assistant", "system": "system"}.get(direction)
    )
    if role is None:
        return None
    text = "" if row.get("text_placeholder") is True else str(row.get("text") or "")
    if row.get("type") in _HOST_PINNED_NOTICES:
        text = strip_markdown(text)
    if not text.strip():
        return None
    return {"role": role, "text": text, "ts": str(row.get("ts") or "")}


def archive_evidence(
    root: Any,
    conn: sqlite3.Connection,
    staged: Optional[_StagedFiles] = None,
) -> Tuple[List[Dict[str, Any]], List[str], Callable[[Any, Any], Optional[Dict[str, str]]]]:
    """Prepare recognized historical Project rooms, typed evidence limits and inert row placement.

    Returns ``(projects, limits, place)``:
    - ``projects``: Project-only room dicts ``{"room": str(chat_id), "chat_id": int, "name": str}``,
      ordered by newest ``rooms.activity_at`` then ``(name.casefold(), project_id)``.
    - ``limits``: non-numeric limit codes (``placement_unproven`` plus any applicable
      ``bindings_unavailable`` or ``rooms_withheld_unverified``).
    - ``place(selected_room, stored_row)``: returns inert ``{"role", "text", "ts"}`` or ``None`` for
      Main (``room == "main"``) or a recognized Project room.
    """
    from ouroboros.project_dialogue import ROOM_FIXED_ROW_TYPES
    from ouroboros.room_membership import room_membership

    root_path = pathlib.Path(root)
    if staged is None:  # a caller holding a dialogue snapshot should stage first (stage_files)
        staged = stage_files(root_path)
    detailed_rooms, withheld = _recognized_rooms(conn, root_path, staged, read_bytes=_READ_BYTES)

    fixed_kinds = ROOM_FIXED_ROW_TYPES - {"project_question_pointer"}
    pairs = {(entry["project_id"], entry["chat_id"]) for entry in detailed_rooms}
    chats = {entry["chat_id"] for entry in detailed_rooms}
    placed_tasks = {
        str(task): target[1]
        for task, row in (staged.bindings or {}).items()
        if (target := _binding_target(row)) in pairs
    }

    def resolve(task: Any = None, *_lineage: Any) -> int:
        return placed_tasks.get(task, 0) if isinstance(task, str) else 0

    def readable(row: Mapping[str, Any], written: Optional[int]) -> bool:
        typed, kind = _kind(row)
        if not typed or written is None or written == HIDDEN_CHAT_ID or is_a2a_chat_id(written) or _foreign(row):
            return False
        if kind:
            return kind in fixed_kinds
        if not any(row.get(key) for key in _TASK_KEYS):
            return row.get("direction") == "in"
        return bool(resolve(row.get("task_id")) and _plain_conversation_counts(row))

    # The pager only selects rows at the exact stored chat address. Reuse
    # normal room membership to withhold rows subsequently bound elsewhere;
    # never splice cross-room origins or task subtrees into an incomplete page.
    room_chats = {entry['room']: entry['chat_id'] for entry in detailed_rooms}
    room_chats[MAIN] = WEB_UI_CHAT_ID
    members = {key: room_membership(chat, chats, [], resolve) for key, chat in room_chats.items()}

    def place(selected_room, row):
        if not isinstance(selected_room, Mapping) or not isinstance(row, dict):
            return None
        key = selected_room.get('room')
        if not isinstance(key, str) or key not in room_chats:
            return None
        chat = room_chats[key]
        if selected_room.get('chat_id', chat) != chat or _written(row) != chat:
            return None
        if not readable(row, chat) or not members[key](chat, row):
            return None
        return _format_archive_message(row)

    projects = [{"room": entry["room"], "chat_id": entry["chat_id"], "name": entry["name"]} for entry in detailed_rooms]
    limits = [
        "placement_unproven",
        *(["bindings_unavailable"] if staged.bindings is None else []),
        *(["rooms_withheld_unverified"] if withheld else []),
    ]
    place.fingerprint = _view(sorted(pairs), placed_tasks, sorted(limits))
    return projects, limits, place


__all__ = ["MAIN", "archive_evidence", "files_unchanged", "stage_files"]
