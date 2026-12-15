"""Focused unit tests for source-backed historical room discovery and placement (#4149)."""
from __future__ import annotations

import hashlib
import json
import pathlib
from typing import Any, Dict, Iterable, List

import pytest

from ouroboros import dialogue_store as ds
from ouroboros import room_archive_evidence as evidence
from ouroboros import store_empty
from ouroboros.contracts.chat_id_policy import project_chat_id
from ouroboros.store import StoreError

TS = "2026-11-17T10:00:00Z"
ORIGIN = "Please do the beta work"


@pytest.fixture
def root(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setenv("OUROBOROS_DATA_DIR", str(tmp_path))
    return tmp_path


def _project_row(pid: str, name: str, **extra: Any) -> Dict[str, Any]:
    return {
        "id": pid,
        "name": name,
        "chat_id": project_chat_id(pid),
        "working_dir": "",
        "origin": "owner_ui",
        "created_at": TS,
        "last_active_at": TS,
        "lifecycle": "active",
        "routing_generation": 0,
        "routing_incarnation": hashlib.sha256(pid.encode("utf-8")).hexdigest()[:32],
        "visible_revision": 0,
        "pinned": False,
        "delete_error": "",
        **extra,
    }


def _write_registry(root: pathlib.Path, rows: Iterable[Any]) -> pathlib.Path:
    state = root / "state"
    state.mkdir(parents=True, exist_ok=True)
    target = state / "projects.json"
    target.write_text(json.dumps({"projects": list(rows), "_schema_version": 2}), encoding="utf-8")
    return target


def _binding(
    task_id: str,
    pid: str,
    *,
    origin: str = "",
    origin_id: str = "",
    origin_ts: str = TS,
    chat_id: Any = None,
) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "task_id": task_id,
        "project_id": pid,
        "project_chat_id": project_chat_id(pid) if chat_id is None else chat_id,
        "bound_at": TS,
    }
    if origin:
        digest = hashlib.sha256(" ".join(origin.split()).encode("utf-8")).hexdigest()
        row["source_ref"] = {
            "chat_id": 1,
            "client_message_id": origin_id,
            "ts": origin_ts,
            "text_sha256": digest,
        }
        row["source_text"] = origin
    else:
        row["origin_absent"] = "system"
    return row


def _write_bindings(root: pathlib.Path, rows: Iterable[Dict[str, Any]]) -> pathlib.Path:
    state = root / "state"
    state.mkdir(parents=True, exist_ok=True)
    target = state / "project_task_bindings.json"
    target.write_text(
        json.dumps({"bindings": {row["task_id"]: row for row in rows}, "_schema_version": 1}),
        encoding="utf-8",
    )
    return target


def _seed_world(root: pathlib.Path) -> Dict[str, int]:
    state = root / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "projects.json.committed").write_bytes(b"")
    alpha, beta, gamma = (project_chat_id(pid) for pid in ("alpha", "beta", "gamma"))
    delta, epsilon = project_chat_id("delta"), project_chat_id("epsilon")
    owner = {"direction": "in", "task_id": "", "ts": TS, "source": "web"}
    out = {"direction": "out", "ts": TS, "source": "web"}
    host = {"direction": "out", "role": "system", "ts": TS}
    for row in [
        {**owner, "chat_id": 1, "text": "main owner", "client_message_id": "cm-main"},
        {**owner, "chat_id": 1, "text": ORIGIN, "client_message_id": "cm-beta"},
        {**out, "chat_id": 1, "task_id": "direct-1", "text": "main reply"},
        {**owner, "chat_id": alpha, "text": "alpha owner"},
        {**out, "chat_id": alpha, "task_id": "alpha-task", "text": "alpha reply"},
        {**out, "chat_id": 1, "task_id": "beta-task", "text": "beta reply before the move"},
        {**out, "chat_id": beta, "task_id": "beta-task", "text": "beta reply"},
        {**out, "chat_id": beta, "task_id": "beta-task", "delegation_role": "subagent", "text": "beta subagent"},
        {**out, "chat_id": beta, "task_id": "beta-task", "card_row": "timeline", "text": "beta card timeline"},
        {**out, "chat_id": 1, "task_id": "beta-task", "type": "main_notice", "text": "beta notice to main"},
        {
            **host, "chat_id": 1, "task_id": "beta-task", "type": "project_handoff",
            "system_type": "project_handoff", "project_id": "beta", "project_name": "Beta room", "text": "Beta room",
        },
        {
            **host, "chat_id": 1, "task_id": "alpha-task", "type": "project_completion_summary",
            "system_type": "project_completion_summary", "project_id": "alpha",
            "project_name": "Alpha room", "text": "**Alpha room** · Done",
        },
        {
            **host, "chat_id": 1, "task_id": "lost-task", "type": "task_not_started",
            "system_type": "task_not_started", "text": "main notice: not started",
        },
        {
            **host, "chat_id": beta, "task_id": "beta-task", "type": "steer_not_delivered",
            "system_type": "steer_not_delivered", "text": "beta notice: steer not delivered",
        },
        {
            **out, "chat_id": beta, "task_id": "beta-task", "type": "quiz", "text": "beta question",
            "quiz": {"quiz_id": "q1", "question": "beta question", "options": [{"label": "Yes"}]},
        },
        {**owner, "chat_id": beta, "task_id": "beta-task", "type": "quiz_answer", "text": "beta answer"},
        {**out, "chat_id": 1, "task_id": "beta-task", "type": "document", "text": "beta document caption"},
        {**out, "chat_id": beta, "task_id": "beta-task", "type": "card", "text": "beta card"},
        {
            **host, "chat_id": 1, "task_id": "beta-task", "type": "project_question_pointer",
            "text": "Unanswered in Beta room",
        },
        {**owner, "chat_id": gamma, "text": "gamma owner"},
        {**owner, "chat_id": delta, "text": "delta owner"},
        {**owner, "chat_id": epsilon, "text": "epsilon owner"},
        {**owner, "chat_id": 1, "text": "private contact", "presence_contact": {"place": "x"}},
        {**owner, "chat_id": 1, "text": "place arrival", "source": "presence:telegram"},
        {**owner, "chat_id": 0, "text": "hidden partition"},
        {**owner, "chat_id": -1001, "text": "a2a traffic"},
        {"direction": "in", "ts": TS, "text": "no stored chat"},
        {**owner, "chat_id": "1", "text": "string chat"},
        {**owner, "chat_id": 1, "task_id": "beta-task", "text": "owner steering a task"},
        {**owner, "chat_id": 1, "type": "quiz_answer", "text": "owner answer"},
        {**owner, "chat_id": True, "text": "boolean chat"},
        {**owner, "chat_id": 1, "text": "placeholder only", "text_placeholder": True},
    ]:
        ds.append(root, "chat", row)
    _write_bindings(root, [_binding("beta-task", "beta", origin=ORIGIN, origin_id="cm-beta")])
    return {"alpha": alpha, "beta": beta, "gamma": gamma, "delta": delta, "epsilon": epsilon}


def _all_stored_rows(conn) -> List[Dict[str, Any]]:
    rows = conn.execute("SELECT body FROM dialogue WHERE stream='chat' ORDER BY seq ASC").fetchall()
    return [ds.decode(body) for (body,) in rows]


def _placed_by_exact_chat(conn, place, room_dict: Dict[str, Any]) -> List[Dict[str, str]]:
    chat_id = 1 if room_dict["room"] == "main" else room_dict["chat_id"]
    rows = conn.execute(
        "SELECT body FROM dialogue INDEXED BY dialogue_room WHERE stream='chat' AND chat_id=? ORDER BY seq ASC",
        (chat_id,),
    ).fetchall()
    return [msg for (body,) in rows if (msg := place(room_dict, ds.decode(body))) is not None]


def _placed_across_all_candidates(conn, place, room_dict: Any) -> List[Dict[str, str]]:
    return [msg for row in _all_stored_rows(conn) if (msg := place(room_dict, row)) is not None]


def _offered_names(root: pathlib.Path) -> set[str]:
    with ds.transaction(root, write=False, existing_only=True) as conn:
        projects, _limits, _place = evidence.archive_evidence(root, conn)
        return {p["name"] for p in projects}


MAIN_TEXTS = [
    "main owner",
    ORIGIN,
    "beta notice to main",
    "Beta room",
    "Alpha room · Done",
    "main notice: not started",
]
BETA_EXACT_CHAT_TEXTS = [
    "beta reply",
    "beta notice: steer not delivered",
]
NEVER_SHOWN = {
    "main reply", "alpha reply", "beta subagent", "beta card timeline",
    "gamma owner", "delta owner", "epsilon owner", "private contact", "place arrival",
    "hidden partition", "a2a traffic", "no stored chat", "string chat",
    "owner answer", "boolean chat", "placeholder only",
    "beta question", "beta answer", "beta document caption", "beta card",
    "Unanswered in Beta room",
}


def test_minimal_public_surface_and_exact_partition_placement(root: pathlib.Path) -> None:
    assert evidence.__all__ == ["MAIN", "archive_evidence", "files_unchanged", "stage_files"]
    rooms = _seed_world(root)
    with ds.transaction(root, write=False, existing_only=True) as conn:
        projects, limits, place = evidence.archive_evidence(root, conn)
        assert limits == ["placement_unproven"]
        assert projects == [
            {"room": str(rooms["alpha"]), "chat_id": rooms["alpha"], "name": "Alpha room"},
            {"room": str(rooms["beta"]), "chat_id": rooms["beta"], "name": "Beta room"},
        ]
        for proj in projects:
            assert set(proj.keys()) == {"room", "chat_id", "name"}

        main_room = {"room": "main", "chat_id": 1, "name": "Main"}
        alpha_room, beta_room = projects[0], projects[1]

        main_msgs = _placed_by_exact_chat(conn, place, main_room)
        assert [m["text"] for m in main_msgs] == MAIN_TEXTS
        assert [m["role"] for m in main_msgs] == ["user", "user", "assistant", "system", "system", "system"]
        for m in main_msgs:
            assert set(m.keys()) == {"role", "text", "ts"}

        alpha_msgs = _placed_by_exact_chat(conn, place, alpha_room)
        assert [m["text"] for m in alpha_msgs] == ["alpha owner"]

        beta_exact_msgs = _placed_by_exact_chat(conn, place, beta_room)
        assert [m["text"] for m in beta_exact_msgs] == BETA_EXACT_CHAT_TEXTS

        beta_all_msgs = _placed_across_all_candidates(conn, place, beta_room)
        assert [m["text"] for m in beta_all_msgs] == BETA_EXACT_CHAT_TEXTS

        for selected in (main_room, alpha_room, beta_room):
            shown = {m["text"] for m in _placed_across_all_candidates(conn, place, selected)}
            assert not (shown & NEVER_SHOWN)

        for unknown in (
            {"room": str(rooms["gamma"]), "chat_id": rooms["gamma"], "name": "Gamma"},
            {"room": "0", "chat_id": 0, "name": "Hidden"},
            {"room": "-1001", "chat_id": -1001, "name": "A2A"},
            {"room": "main", "chat_id": rooms["beta"], "name": "Mismatch"},
            {"room": str(rooms["beta"]), "chat_id": rooms["alpha"], "name": "Mismatch"},
            str(rooms["gamma"]),
            None,
            123,
        ):
            assert _placed_across_all_candidates(conn, place, unknown) == []


def test_store_markers_name_rooms_while_bare_idle_and_reset_shelves_do_not(
    root: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ouroboros import utils

    _seed_world(root)
    marked = root / "projects" / "delta"
    bare = root / "projects" / "epsilon"
    idle = root / "projects" / "idle"
    kept = root / "projects" / ".before-reset-20260101-0123abcd"
    for folder in (marked, bare, idle, kept / "zeta"):
        folder.mkdir(parents=True)
    (marked / ".project.json").write_text(json.dumps({"id": "delta", "name": "Delta room"}), encoding="utf-8")
    (idle / ".project.json").write_text(json.dumps({"id": "idle", "name": "Idle room"}), encoding="utf-8")
    (kept / "zeta" / ".project.json").write_text(json.dumps({"id": "zeta", "name": "Zeta room"}), encoding="utf-8")

    marker_reads: List[str] = []
    orig_snapshot = utils.json_snapshot

    def spy_snapshot(path: pathlib.Path, **kwargs: Any):
        if path.name == ".project.json":
            marker_reads.append(path.parent.name)
        return orig_snapshot(path, **kwargs)

    monkeypatch.setattr(utils, "json_snapshot", spy_snapshot)
    assert _offered_names(root) == {"Alpha room", "Beta room", "Delta room"}
    # Markers are staged before the dialogue snapshot (no SQL transaction spans file I/O), so every bounded
    # store candidate marker is read up front; an idle room is still never offered, and reset shelves are
    # never candidates at all.
    assert sorted(marker_reads) == ["delta", "idle"], "reset-archived markers are never opened"


def test_tombstones_staged_envelopes_duplicates_and_conflicts_fail_closed(root: pathlib.Path) -> None:
    rooms = _seed_world(root)
    reg = [
        _project_row("alpha", "Alpha room"),
        _project_row("beta", "Beta room"),
        _project_row("gamma", "Gamma room"),
    ]

    for tomb_row in (
        {**reg[1], "lifecycle": "tombstoned"},
        {**reg[1], "lifecycle": "tombstoned", "chat_id": "not-an-int"},
        {**reg[1], "lifecycle": "tombstoned", "chat_id": None, "routing_generation": "bad"},
        {**reg[1], "chat_id": [rooms["beta"]]},
        {**reg[1], "lifecycle": 7},
        {**reg[1], "lifecycle": ["tombstoned"]},
    ):
        _write_registry(root, [reg[0], tomb_row, {"name": "no identity"}])
        assert _offered_names(root) == {"Alpha room"}, tomb_row

    _write_registry(root, [*reg, {**reg[1], "name": "Beta twin"}])
    assert _offered_names(root) == {"Alpha room", "Gamma room"}

    _write_registry(root, [*reg, _project_row("ghost", "Ghost", chat_id=rooms["alpha"], lifecycle="tombstoned")])
    assert _offered_names(root) == {"Beta room", "Gamma room"}

    _write_registry(root, [{"id": "Alpha", "name": "Bad case", "chat_id": rooms["alpha"]}])
    assert _offered_names(root) == {"Beta room"}

    (root / "state" / "projects.json").unlink()
    _write_bindings(root, [
        _binding("beta-task", "beta", origin=ORIGIN, origin_id="cm-beta"),
        _binding("other-task", "beta", chat_id=rooms["gamma"]),
    ])
    assert _offered_names(root) == {"Alpha room"}

    _write_bindings(root, [
        _binding("beta-task", "beta", origin=ORIGIN, origin_id="cm-beta"),
        {**_binding("odd-task", "beta"), "project_chat_id": "not-a-chat"},
    ])
    assert _offered_names(root) == {"Alpha room"}

    # Certified .committed and transient .staged tombstones both withhold stale active rows.
    _write_bindings(root, [_binding("beta-task", "beta", origin=ORIGIN, origin_id="cm-beta")])
    _write_registry(root, [reg[0], reg[1]])
    for envelope_name in ("projects.json.committed", "projects.json.staged"):
        target = root / "state" / envelope_name
        target.write_text(
            json.dumps({
                "format": "ouroboros.project_registry.committed.v1",
                "status": "certified" if envelope_name.endswith('committed') else "staged",
                "payload": json.dumps({"projects": [reg[0], {**reg[1], "lifecycle": "tombstoned"}]}),
            }),
            encoding="utf-8",
        )
        assert _offered_names(root) == {"Alpha room"}, envelope_name
        target.unlink()


def test_corrupt_or_duplicate_key_bindings_report_bindings_unavailable(root: pathlib.Path) -> None:
    rooms = _seed_world(root)
    bindings_file = root / "state" / "project_task_bindings.json"

    for payload in ("{not valid json", '{"bindings": []}', '{"bindings": {"a": 1, "a": 2}}'):
        bindings_file.write_text(payload, encoding="utf-8")
        with ds.transaction(root, write=False, existing_only=True) as conn:
            projects, limits, place = evidence.archive_evidence(root, conn)
            assert "bindings_unavailable" in limits
            beta_room = next(r for r in projects if r["chat_id"] == rooms["beta"])
            assert [m["text"] for m in _placed_across_all_candidates(conn, place, beta_room)] == [
                "beta notice: steer not delivered",
            ]

    bindings_file.unlink()
    with ds.transaction(root, write=False, existing_only=True) as conn:
        _projects, limits, _place = evidence.archive_evidence(root, conn)
        assert "bindings_unavailable" not in limits


def test_truncated_window_withholds_non_derived_chat_and_discloses_limit(
    root: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "state" / "projects.json.committed").write_bytes(b"")
    pid = "legacy"
    other_chat = project_chat_id(pid) + 1
    host = {"direction": "out", "role": "system", "ts": TS, "chat_id": 1}
    ds.append(root, "chat", {**host, "type": "project_started", "project_id": pid,
                             "project_name": "Legacy room", "text": "Legacy room"})
    for name in ("uno", "dos", "tres"):
        ds.append(root, "chat", {**host, "type": "project_started", "project_id": name,
                                 "project_name": name, "text": name})
    _write_bindings(root, [_binding("legacy-task", pid, chat_id=other_chat), _binding("uno-task", "uno")])

    monkeypatch.setattr(evidence, "_EVIDENCE_ROWS", 2)
    with ds.transaction(root, write=False, existing_only=True) as conn:
        projects, limits, _place = evidence.archive_evidence(root, conn)
        assert "rooms_withheld_unverified" in limits
        assert {p["name"] for p in projects} == {"uno"}

    monkeypatch.setattr(evidence, "_EVIDENCE_ROWS", 200)
    with ds.transaction(root, write=False, existing_only=True) as conn:
        projects, limits, _place = evidence.archive_evidence(root, conn)
        assert "rooms_withheld_unverified" not in limits
        assert all(p["chat_id"] != other_chat for p in projects)


def test_notice_discovery_strips_large_payloads_and_filters_foreign_audiences(
    root: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_world(root)
    host = {"direction": "out", "role": "system", "ts": TS, "chat_id": 1}
    for pid in ("zeta", "eta", "theta", "iota"):
        ds.append(root, "chat", {"direction": "in", "ts": TS, "chat_id": project_chat_id(pid), "text": f"{pid} owner"})
    ds.append(root, "chat", {**host, "type": "project_started", "project_id": "zeta",
                             "project_name": "Zeta room", "text": "Zeta room", "presence_contact": {"place": "x"}})
    ds.append(root, "chat", {**host, "type": "project_started", "project_id": "eta",
                             "project_name": "Eta room", "text": "Eta room",
                             "completion_answer": "Large ignored body. " * 400})
    ds.append(root, "chat", {**host, "type": "project_started", "project_id": "theta",
                             "project_name": "Theta room", "text": "Theta room", "task_id": "fixture",
                             "quiz": {
                                 "question": "Another set of choices. " * 200,
                                 "presence_contact": {
                                     "task_id": "fixture", "binding_id": "b1", "source_event_id": "e1",
                                 },
                             }})
    ds.append(root, "chat", {**host, "type": "project_started", "project_id": "iota",
                             "project_name": "Iota room", "text": "Iota room", "chat_id": True})

    monkeypatch.setattr(evidence, "_READ_BYTES", 4096)
    with ds.transaction(root, write=False, existing_only=True) as conn:
        projects, _limits, place = evidence.archive_evidence(root, conn)
        names = {p["name"] for p in projects}
        assert "Eta room" in names
        assert not ({"Zeta room", "Theta room", "Iota room"} & names)
        main_texts = {m["text"] for m in _placed_across_all_candidates(conn, place, {"room": "main"})}
        assert not ({"Zeta room", "Theta room", "Iota room"} & main_texts)

    monkeypatch.setattr(evidence, "_READ_BYTES", 16)
    with ds.transaction(root, write=False, existing_only=True) as conn:
        with pytest.raises(StoreError):
            evidence.archive_evidence(root, conn)


def test_cross_chat_tasks_and_sources_do_not_move_between_historical_rooms(root):
    rooms = _seed_world(root)
    ds.append(root, 'chat', {'direction': 'out', 'chat_id': 47, 'task_id': 'beta-task',
                             'source': 'telegram', 'text': 'Written elsewhere'})
    with ds.transaction(root, write=False, existing_only=True) as conn:
        projects, _limits, place = evidence.archive_evidence(root, conn)
        beta = next(room for room in projects if room['chat_id'] == rooms['beta'])
        assert [m['text'] for m in _placed_across_all_candidates(conn, place, beta)] == BETA_EXACT_CHAT_TEXTS


def test_read_only_invariants_no_writes_no_cutover_no_read_credit(root: pathlib.Path) -> None:
    # Empty in-memory schema writes nothing to disk.
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "state" / "projects.json.committed").write_bytes(b"")
    with store_empty.empty_store(ds._SCHEMA) as empty_conn:
        projects, limits, _place = evidence.archive_evidence(root, empty_conn)
        assert projects == [] and limits == ["placement_unproven"]
    assert not ds.present(root)

    # Seeded world: archive_evidence + place write nothing, mint no registry/lock, and grant no read credit.
    rooms = _seed_world(root)
    state_dir = root / "state"
    state_before = {
        p.name: p.read_bytes() for p in state_dir.iterdir()
        if p.is_file() and p.name != "dialog.sqlite-shm"
    }
    rooms_before = ds.rooms(root)
    counts_before = ds.counts(root)

    with ds.transaction(root, write=False, existing_only=True) as conn:
        projects, limits, place = evidence.archive_evidence(root, conn)
        assert len(projects) == 2 and limits == ["placement_unproven"]
        alpha_room = next(p for p in projects if p["chat_id"] == rooms["alpha"])
        assert _placed_by_exact_chat(conn, place, alpha_room) == [
            {"role": "user", "text": "alpha owner", "ts": TS},
        ]
        assert place.fingerprint

    state_after = {
        p.name: p.read_bytes() for p in state_dir.iterdir()
        if p.is_file() and p.name != "dialog.sqlite-shm"
    }
    assert state_after == state_before
    assert not (state_dir / "projects.json").exists()
    assert not (state_dir / "projects.json.lock").exists()
    assert ds.rooms(root) == rooms_before
    assert ds.counts(root) == counts_before


def _archive_world(root: pathlib.Path) -> Dict[str, int]:
    rooms = _seed_world(root)
    (root / "state" / "projects.json").write_text("{incomplete", encoding="utf-8")
    store = root / "projects" / "beta"
    store.mkdir(parents=True)
    (store / ".project.json").write_text(json.dumps({"id": "beta", "name": "Beta marker"}), encoding="utf-8")
    return rooms


def test_archive_page_reads_no_filesystem_evidence_inside_the_dialogue_snapshot(
    root: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    from ouroboros import room_archive, utils

    _archive_world(root)
    state = {"open": False, "txns": 0, "reads": 0}
    real_transaction = ds.transaction

    @contextmanager
    def watched(*args, **kwargs):
        state["open"] = True
        state["txns"] += 1
        try:
            with real_transaction(*args, **kwargs) as conn:
                yield conn
        finally:
            state["open"] = False

    def guard(name):
        real = getattr(evidence if hasattr(evidence, name) else utils, name)

        def wrapper(*args, **kwargs):
            state["reads"] += 1
            assert not state["open"], f"{name} ran inside the dialogue read transaction"
            return real(*args, **kwargs)

        return wrapper

    monkeypatch.setattr(ds, "transaction", watched)
    for name in ("_bindings", "_registry_evidence", "_store_candidates", "_read_json_doc"):
        monkeypatch.setattr(evidence, name, guard(name))
    monkeypatch.setattr(utils, "json_snapshot", guard("json_snapshot"))
    page = room_archive.archive_page(root, "main")
    assert page["state"] == "available" and state["txns"] == 1 and state["reads"] >= 4
    assert [room["name"] for room in page["rooms"]] == ["Main", "Alpha room", "Beta marker"]


def test_archive_page_treats_a_source_edit_during_the_snapshot_as_a_changed_view(
    root: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ouroboros import room_archive

    _archive_world(root)
    assert room_archive.archive_page(root, "main")["state"] == "available"
    real_read = room_archive._read_page

    def edit_then_read(*args, **kwargs):
        # A writer replaces a staged source after it was read but before the page is returned.
        _write_bindings(root, [_binding("beta-task", "beta", origin=ORIGIN, origin_id="cm-beta"),
                               _binding("late-task", "alpha")])
        return real_read(*args, **kwargs)

    monkeypatch.setattr(room_archive, "_read_page", edit_then_read)
    with pytest.raises(room_archive.ArchiveCursorError) as caught:
        room_archive.archive_page(root, "main")
    assert caught.value.reason == "archive_cursor_changed"


def test_files_unchanged_detects_marker_and_store_changes(root: pathlib.Path) -> None:
    _archive_world(root)
    staged = evidence.stage_files(root)
    assert staged.markers["beta"]["name"] == "Beta marker"
    assert evidence.files_unchanged(root, staged)
    (root / "projects" / "beta" / ".project.json").write_text(
        json.dumps({"id": "beta", "name": "Renamed"}), encoding="utf-8")
    assert not evidence.files_unchanged(root, staged)
    staged = evidence.stage_files(root)
    (root / "projects" / "newcomer").mkdir()
    assert not evidence.files_unchanged(root, staged)
