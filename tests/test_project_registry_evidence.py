"""Focused unit tests for read-only Project dialogue history evidence and its partial index."""

from __future__ import annotations

from contextlib import contextmanager
import json

import pytest

from ouroboros import dialogue_history_evidence as dhe
from ouroboros import dialogue_import as di
from ouroboros import dialogue_store as ds
from ouroboros import place_arrivals
from ouroboros import project_registry_recovery as prr
from ouroboros import projects_registry as pr
from ouroboros import store
from ouroboros.contracts.chat_id_policy import project_chat_id
from supervisor.state_initialization import complete, mark_pending, witness_path


@contextmanager
def _metered_sql(monkeypatch):
    """Measure SQL statements and SQLite VM steps through ``dialogue_store.transaction``."""
    counts = {"statements": 0, "steps": 0}
    real_txn = ds.transaction

    @contextmanager
    def traced(*args, **kwargs):
        with real_txn(*args, **kwargs) as conn:
            conn.set_trace_callback(lambda _: counts.__setitem__("statements", counts["statements"] + 1))
            conn.set_progress_handler(lambda: counts.__setitem__("steps", counts["steps"] + 1) or 0, 1)
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)
                conn.set_progress_handler(None, 0)

    with monkeypatch.context() as patched:
        patched.setattr(ds, "transaction", traced)
        yield counts


def _has_web_inbound_index(root) -> bool:
    with ds.transaction(root, write=False, existing_only=True) as conn:
        return bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                (ds.WEB_INBOUND_INDEX_NAME,),
            ).fetchone()
        )


def test_fresh_root_lacks_project_history_and_does_not_create_dialog_db(tmp_path):
    assert dhe.could_lack_project_history(tmp_path) is True
    assert not ds.path(tmp_path).exists()
    assert pr.project_thread_partition(tmp_path) == frozenset()
    assert not ds.path(tmp_path).exists()


def test_saved_dialogue_store_project_chat_blocks_fresh_claim_and_invalidates_partition(tmp_path):
    # Initially fresh -> empty partition.
    assert pr.project_thread_partition(tmp_path) == frozenset()

    # Append a chat row for a project chat_id in dialog.sqlite.
    p_chat = project_chat_id("historic")
    ds.append(
        tmp_path,
        "chat",
        {"ts": "2026-12-14T00:00:00+00:00", "chat_id": p_chat, "source": "web", "direction": "in", "text": "hello"},
    )

    assert dhe.could_lack_project_history(tmp_path) is False
    assert prr.could_be_first_registry(tmp_path) is False
    assert pr.project_thread_partition(tmp_path) is None
    with pytest.raises(pr.RegistryUnavailableError) as exc_info:
        pr.list_reserved_projects(tmp_path, strict=True)
    assert exc_info.value.kind == "missing_with_evidence"


def test_owner_main_chat_in_dialogue_store_does_not_count_as_project_history(tmp_path):
    ds.append(
        tmp_path,
        "chat",
        {"ts": "2026-12-14T00:00:00+00:00", "chat_id": 1, "direction": "in", "text": "main hi"},
    )
    assert dhe.could_lack_project_history(tmp_path) is True
    assert prr.could_be_first_registry(tmp_path) is True
    assert pr.list_reserved_projects(tmp_path, strict=True) == []


def test_legacy_unimported_chat_jsonl_raises_import_pending_without_importing(tmp_path):
    chat_log = tmp_path / "logs" / "chat.jsonl"
    chat_log.parent.mkdir(parents=True, exist_ok=True)
    chat_log.write_text(
        json.dumps({"chat_id": project_chat_id("oldroom"), "text": "hi"}) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(dhe.ProjectHistoryImportPending):
        dhe.could_lack_project_history(tmp_path)
    # Must NOT have created dialog.sqlite!
    assert not ds.path(tmp_path).exists()

    # Strict registry readers fail closed with history_import_pending.
    with pytest.raises(pr.RegistryUnavailableError) as exc_info:
        pr.list_reserved_projects(tmp_path, strict=True)
    assert exc_info.value.kind == "history_import_pending"
    assert pr.project_thread_partition(tmp_path) is None


def test_corrupt_dialog_sqlite_fails_closed_as_not_lacking_history(tmp_path):
    db_path = ds.path(tmp_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"not a valid sqlite database")

    assert not dhe.could_lack_project_history(tmp_path)
    assert prr.could_be_first_registry(tmp_path) is False
    assert pr.project_thread_partition(tmp_path) is None


def test_workspace_only_shelf_without_marker_is_not_registry_evidence(tmp_path):
    # A workspace-task shelf proj_<hash> without .project.json is not a room marker.
    shelf = tmp_path / "projects" / "proj_abcdef012345"
    shelf.mkdir(parents=True)
    (shelf / "notes.txt").write_text("scratch", encoding="utf-8")

    assert prr.has_registry_evidence(tmp_path) is False
    assert prr.could_be_first_registry(tmp_path) is True

    # Adding .project.json turns it into registry evidence and invalidates partition!
    assert pr.project_thread_partition(tmp_path) == frozenset()
    (shelf / ".project.json").write_text(json.dumps({"id": "proj_abcdef012345"}), encoding="utf-8")
    assert prr.has_registry_evidence(tmp_path) is True
    assert pr.project_thread_partition(tmp_path) is None


@pytest.mark.parametrize("journal_mode", ["PERSIST", "WAL"])
def test_web_ingress_proof_reflects_wal_updates_and_owner_controls_immediately(
    tmp_path, monkeypatch, journal_mode
):
    """Changing owner bindings, the initialization witness, or appending rows in PERSIST
    or WAL mode is observed immediately on the next first-use proof."""
    monkeypatch.setattr(store, "_journal_mode", lambda *_: journal_mode)

    external = project_chat_id("remote-owner-chat")
    init_id = mark_pending(tmp_path, origin="first_boot")
    assert complete(tmp_path, init_id, adopted=False)
    state_file = tmp_path / "state" / "state.json"
    state_file.write_text(
        json.dumps({"initialization_id": init_id, "owner_external_chat_id": external + 1}),
        encoding="utf-8",
    )
    ds.append(
        tmp_path,
        "chat",
        {
            "ts": "2026-12-14T00:00:00+00:00",
            "chat_id": external,
            "direction": "in",
            "source": "web",
            "text": "An answer",
            "late_answer": {"task_id": "earlier-work", "quiz_id": "q1"},
        },
    )

    # Owner bindings name a different chat -> ambiguous, refused.
    assert dhe.could_lack_project_history(tmp_path) is False

    # In-place update of state.json binds `external` -> cleared immediately.
    state_file.write_text(
        json.dumps({"initialization_id": init_id, "owner_external_chat_id": external}),
        encoding="utf-8",
    )
    assert dhe.could_lack_project_history(tmp_path) is True

    # Moving initialization witness to pending invalidates owner-control authority immediately.
    w_path = witness_path(tmp_path)
    saved_witness = w_path.read_bytes()
    w_path.write_text(
        json.dumps({"schema_version": 1, "phase": "pending", "initialization_id": init_id}),
        encoding="utf-8",
    )
    assert dhe.could_lack_project_history(tmp_path) is False

    # Restoring witness clears again; appending a Main row keeps first use valid.
    w_path.write_bytes(saved_witness)
    assert dhe.could_lack_project_history(tmp_path) is True
    ds.append(
        tmp_path,
        "chat",
        {"ts": "2026-12-14T00:01:00+00:00", "chat_id": 1, "direction": "in", "source": "web", "text": "main turn"},
    )
    assert dhe.could_lack_project_history(tmp_path) is True

    # Appending an ambiguous non-Main web row into DB/WAL immediately blocks first use.
    ds.append(
        tmp_path,
        "chat",
        {
            "ts": "2026-12-14T00:02:00+00:00",
            "chat_id": project_chat_id("unregistered-room"),
            "direction": "in",
            "source": "web",
            "text": "room turn",
        },
    )
    assert dhe.could_lack_project_history(tmp_path) is False
    assert pr.project_thread_partition(tmp_path) is None


def test_first_use_proof_sql_work_is_bounded_cold_and_hot_across_foreign_place_rows(tmp_path, monkeypatch):
    """Both cold and repeated hot first-use proofs do identical O(1) SQL work across
    10 vs 300 foreign Place rows (even after place indexes exist), and still catch web ingress."""
    cold_measurements = {}
    hot_measurements = {}
    for count in (10, 300):
        root = tmp_path / f"foreign_{count}"
        for i in range(count):
            ds.append(
                root,
                "chat",
                {
                    "ts": f"2026-12-14T00:{i // 60:02d}:{i % 60:02d}+00:00",
                    "chat_id": 1000 + i,
                    "direction": "in",
                    "source": "presence:chat",
                    "type": "place_arrival",
                    "text": f"place msg {i}",
                },
            )
        # Build place indexes too so dialogue_room_reading competes in the SQLite planner.
        assert place_arrivals._dialogue_indexes(root) is True

        with ds.transaction(root, write=False, existing_only=True) as conn:
            plan = [
                tuple(row)
                for row in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT chat_id FROM dialogue "
                    "WHERE stream='chat' AND direction='in' AND chat_id>? AND json_extract(body,'$.source')='web'",
                    (1,),
                )
            ]
        assert any(ds.WEB_INBOUND_INDEX_NAME in str(row) for row in plan), plan

        with _metered_sql(monkeypatch) as cold:
            assert dhe.could_lack_project_history(root) is True
        cold_measurements[count] = dict(cold)

        with _metered_sql(monkeypatch) as hot:
            for _ in range(5):
                assert dhe.could_lack_project_history(root) is True
        hot_measurements[count] = dict(hot)

        # Negative control: appending one ambiguous non-Main web row immediately flips to False.
        ds.append(
            root,
            "chat",
            {
                "ts": "2026-12-14T01:00:00+00:00",
                "chat_id": project_chat_id(f"lost-{count}"),
                "direction": "in",
                "source": "web",
                "text": "lost project turn",
            },
        )
        assert dhe.could_lack_project_history(root) is False

    assert cold_measurements[10] == cold_measurements[300] and cold_measurements[10]["steps"] > 0
    assert hot_measurements[10] == hot_measurements[300] and hot_measurements[10]["steps"] > 0


def test_prior_schema_store_works_without_passive_ddl_and_upgrades_on_writable_path(tmp_path):
    """A pre-upgrade store lacking ``dialogue_web_inbound`` is read strictly without DDL
    from passive readers, and receives the index on writable upgrade (or rollback-safely)."""
    ds.append(
        tmp_path,
        "chat",
        {"ts": "2026-12-14T00:00:00+00:00", "chat_id": 500, "direction": "in", "source": "presence:chat", "text": "ext"},
    )
    # Simulate a pre-upgrade store by removing dialogue_web_inbound and clearing process memo.
    with ds.transaction(tmp_path, write=True) as conn:
        conn.execute(f"DROP INDEX IF EXISTS {ds.WEB_INBOUND_INDEX_NAME}")
    ds._WEB_INBOUND_READY.clear()
    assert _has_web_inbound_index(tmp_path) is False

    # Passive evidence read works accurately and MUST NOT run DDL.
    assert dhe.could_lack_project_history(tmp_path) is True
    assert _has_web_inbound_index(tmp_path) is False

    # A rolled-back write transaction must not falsely mark the index ready.
    with pytest.raises(RuntimeError, match="abort"):
        with ds.transaction(tmp_path, write=True):
            raise RuntimeError("abort")
    assert _has_web_inbound_index(tmp_path) is False

    # Explicit writable upgrade via ensure() adds the index cleanly.
    ds.ensure(tmp_path)
    assert _has_web_inbound_index(tmp_path) is True
    assert dhe.could_lack_project_history(tmp_path) is True

    # Drop again and confirm a normal writable append also upgrades the store.
    with ds.transaction(tmp_path, write=True) as conn:
        conn.execute(f"DROP INDEX IF EXISTS {ds.WEB_INBOUND_INDEX_NAME}")
    ds._WEB_INBOUND_READY.clear()
    assert _has_web_inbound_index(tmp_path) is False

    ds.append(
        tmp_path,
        "chat",
        {
            "ts": "2026-12-14T00:05:00+00:00",
            "chat_id": project_chat_id("upgraded-room"),
            "direction": "in",
            "source": "web",
            "text": "project turn",
        },
    )
    assert _has_web_inbound_index(tmp_path) is True
    assert dhe.could_lack_project_history(tmp_path) is False


def test_pending_and_failed_mismatch_imports_are_distinguished(tmp_path):
    """A pending archive segment raises ProjectHistoryImportPending; a mismatched (failed)
    segment refuses first use immediately as missing_with_evidence rather than pending."""
    archive = tmp_path / "archive"
    archive.mkdir(parents=True, exist_ok=True)
    seg_path = archive / "chat_20261016T000000.jsonl"
    seg_path.write_text(
        json.dumps({"ts": "2026-10-16T00:00:00+00:00", "chat_id": 1, "direction": "in", "text": "old"}) + "\n",
        encoding="utf-8",
    )
    ds.ensure(tmp_path)

    with pytest.raises(dhe.ProjectHistoryImportPending):
        dhe.could_lack_project_history(tmp_path)
    with pytest.raises(pr.RegistryUnavailableError) as pending_exc:
        pr.list_reserved_projects(tmp_path, strict=True)
    assert pending_exc.value.kind == "history_import_pending"

    # Mutate archive segment bytes after cutover -> import marks it 'mismatch'.
    seg_path.write_text("changed after cutover\n", encoding="utf-8")
    [segment] = di.pending_segments(tmp_path)
    di.import_segment(tmp_path, "chat", segment["name"])

    assert dhe.could_lack_project_history(tmp_path) is False
    with pytest.raises(pr.RegistryUnavailableError) as failed_exc:
        pr.list_reserved_projects(tmp_path, strict=True)
    assert failed_exc.value.kind == "missing_with_evidence"


def test_project_thread_lens_write_through_and_reset_races(monkeypatch, tmp_path):
    """Warm lens writes through on certified saves (avoiding cold read_primary across
    create, legacy omitted chat_id, and archive) and drops on Reset seal/witness races."""
    mark_pending(tmp_path, origin="boot")
    assert pr.project_thread_chat_ids(tmp_path) == frozenset()
    first = int(pr.create_project(tmp_path, "one")["chat_id"])
    assert pr.project_thread_partition(tmp_path) == frozenset({first})
    key = str(pr._registry_path(tmp_path))
    assert pr._THREAD_LENS_CACHE[key][0] == prr.authority_carrier_stamp(tmp_path)

    read_calls = []
    orig_read_primary = prr.read_primary
    with monkeypatch.context() as m:
        m.setattr(prr, "read_primary", lambda *a, **kw: (read_calls.append(1), orig_read_primary(*a, **kw))[1])
        with pr._file_write_lock(pr._registry_path(tmp_path)):
            raw = pr._load(tmp_path, strict=True)
            raw["projects"].append({"id": "legacy-n", "name": "Legacy"})
            pr._save(tmp_path, raw)
        legacy_chat = project_chat_id("legacy-n")
        read_calls.clear()
        assert pr.project_thread_partition(tmp_path) == frozenset({first, legacy_chat})
        assert read_calls == []
        second = int(pr.create_project(tmp_path, "two")["chat_id"])
        read_calls.clear()
        assert pr.project_thread_partition(tmp_path) == frozenset({first, legacy_chat, second})
        assert read_calls == []
        pr.begin_project_deletion(tmp_path, "two")
        pr.complete_project_deletion(tmp_path, "two")
        read_calls.clear()
        assert pr.project_thread_partition(tmp_path) == frozenset({first, legacy_chat, second})
        assert read_calls == []
        assert pr._THREAD_LENS_CACHE[key][0] == prr.authority_carrier_stamp(tmp_path)

    assert key in pr._THREAD_LENS_CACHE
    orig_publish = prr._publish

    with monkeypatch.context() as m:
        def publish_with_seal_unlink(root, **kwargs):
            res = orig_publish(root, **kwargs)
            prr.seal_path(root).unlink()
            return res

        m.setattr(prr, "_publish", publish_with_seal_unlink)
        pr.create_project(tmp_path, "three")
    assert key not in pr._THREAD_LENS_CACHE
    assert pr.project_thread_partition(tmp_path) is None

    r2 = tmp_path / "r2"
    mark_pending(r2, origin="boot")
    c2 = int(pr.create_project(r2, "alpha")["chat_id"])
    assert pr.project_thread_partition(r2) == frozenset({c2})
    k2 = str(pr._registry_path(r2))
    assert k2 in pr._THREAD_LENS_CACHE

    def publish_with_concurrent_reset(root, **kwargs):
        res = orig_publish(root, **kwargs)
        mark_pending(root, origin="owner_reset")
        return res

    monkeypatch.setattr(prr, "_publish", publish_with_concurrent_reset)
    pr.create_project(r2, "beta")
    assert k2 not in pr._THREAD_LENS_CACHE
    assert pr.project_thread_partition(r2) is None
