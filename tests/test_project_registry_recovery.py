"""Focused unit tests for exact-revision Project registry persistence and recovery."""

from __future__ import annotations

import json
import os
import pathlib

import pytest

from ouroboros import dialogue_store as ds
from ouroboros import project_registry_recovery as prr
from ouroboros import projects_registry as pr
from ouroboros import server_boot
from ouroboros.contracts.chat_id_policy import project_chat_id
from supervisor import state_initialization


def _init_profile(root: pathlib.Path, init_id: str) -> None:
    path = state_initialization.witness_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"schema_version": 1, "initialization_id": init_id, "phase": "complete"}),
        encoding="utf-8",
    )


def test_recovery_immediately_after_writer_exit_reclaims_its_lock(tmp_path):
    import subprocess
    import sys

    pr.create_project(tmp_path, 'apple')
    target = prr.primary_path(tmp_path)
    expected = target.read_bytes()
    target.unlink()
    subprocess.run([sys.executable, '-c', (
        'import os, pathlib, sys\n'
        'from ouroboros.projects_registry import _file_write_lock\n'
        'with _file_write_lock(pathlib.Path(sys.argv[1])): os._exit(0)'
    ), str(target)], check=True, timeout=30)
    assert target.with_name(target.name + '.lock').exists()
    assert prr.reconcile(tmp_path)['status'] == 'restored'
    assert target.read_bytes() == expected


def test_fresh_root_allows_empty_strict_reads_and_partition(tmp_path):
    assert prr.could_be_first_registry(tmp_path) is True
    assert pr.list_reserved_projects(tmp_path, strict=True) == []
    assert pr.reserved_project_chat_ids(tmp_path, strict=True) == set()
    assert pr.project_thread_partition(tmp_path) == frozenset()
    assert prr.reconcile(tmp_path)["status"] == "fresh"
    assert pr.reconcile_projects(tmp_path) == 0
    assert not prr.primary_path(tmp_path).exists()


def test_missing_primary_with_local_evidence_stays_incomplete_and_never_reconstructs(tmp_path):
    # Orphan project shelf with marker + task bindings, no certified copy -> never synthesize!
    shelf = tmp_path / "projects" / "alpha"
    shelf.mkdir(parents=True)
    (shelf / ".project.json").write_text(
        json.dumps({"id": "alpha", "name": "Alpha", "origin": "user"}),
        encoding="utf-8",
    )
    prr.bindings_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    prr.bindings_path(tmp_path).write_text(
        json.dumps({"bindings": {"task-1": {"project_id": "alpha"}}}),
        encoding="utf-8",
    )

    assert prr.could_be_first_registry(tmp_path) is False
    with pytest.raises(pr.RegistryUnavailableError) as exc_info:
        pr.list_reserved_projects(tmp_path, strict=True)
    assert exc_info.value.kind == "missing_with_evidence"
    assert pr.project_thread_partition(tmp_path) is None

    # Boot reconcile must NOT mint rows from shelves/markers/bindings.
    assert pr.reconcile_projects(tmp_path) == 0
    assert not prr.primary_path(tmp_path).exists()
    with pytest.raises(pr.RegistryUnavailableError):
        pr.list_reserved_projects(tmp_path, strict=True)


def test_healthy_empty_primary_does_not_import_orphan_markers_or_bindings(tmp_path):
    # Initialize an explicit empty certified primary, then drop orphan marker/binding.
    with pr._file_write_lock(prr.primary_path(tmp_path)):
        prr.save(tmp_path, {"schema_version": 2, "projects": []})
    shelf = tmp_path / "projects" / "ghost"
    shelf.mkdir(parents=True)
    (shelf / ".project.json").write_text(
        json.dumps({"id": "ghost", "name": "Ghost", "origin": "user"}),
        encoding="utf-8",
    )
    prr.bindings_path(tmp_path).write_text(
        json.dumps({"bindings": {"t1": {"project_id": "ghost"}}}),
        encoding="utf-8",
    )

    assert pr.reconcile_projects(tmp_path) == 0
    assert pr.list_reserved_projects(tmp_path, strict=True) == []
    assert pr.project_thread_partition(tmp_path) == frozenset()


def test_exact_restore_after_missing_corrupt_inplace_and_stale_inplace_via_boot_wrapper(tmp_path):
    _init_profile(tmp_path, "profile-main")
    alpha = pr.create_project(tmp_path, name="Alpha", project_id="alpha", working_dir=str(tmp_path / "w-a"))
    beta = pr.create_project(tmp_path, name="Beta", project_id="beta", parent_id="alpha")
    stale_rev2_bytes = prr.primary_path(tmp_path).read_bytes()

    # Tombstone beta (rev 3 -> rev 4) and preserve custom fields on alpha.
    pr.begin_project_deletion(tmp_path, "beta")
    pr.complete_project_deletion(tmp_path, "beta")
    pr.update_project(
        tmp_path,
        "alpha",
        name="Alpha Prime",
        external_conversation_name="alpha-discord",
        working_dir=str(tmp_path / "w-a2"),
        parent_id="",
    )
    exact_bytes = prr.primary_path(tmp_path).read_bytes()
    expected_chats = frozenset({alpha["chat_id"], beta["chat_id"]})
    assert pr.project_thread_partition(tmp_path) == expected_chats

    # 1) Missing primary
    prr.primary_path(tmp_path).unlink()
    with pytest.raises(pr.RegistryUnavailableError) as exc_info:
        pr.list_reserved_projects(tmp_path, strict=True)
    assert exc_info.value.kind == "missing_with_evidence"
    assert pr.project_thread_partition(tmp_path) is None

    assert server_boot.reconcile_projects(tmp_path) is None
    assert pr.reconcile_projects(tmp_path) == 0
    assert prr.primary_path(tmp_path).read_bytes() == exact_bytes
    assert prr.recovery_notice(tmp_path) == {"kind": "exact_registry_restored"}
    assert pr.get_reserved_project(tmp_path, "beta", strict=True)["lifecycle"] == pr.PROJECT_TOMBSTONED
    restored_alpha = pr.get_reserved_project(tmp_path, "alpha", strict=True)
    assert restored_alpha["name"] == "Alpha Prime"
    assert restored_alpha["working_dir"] == str(tmp_path / "w-a2")
    assert pr.get_reserved_project(tmp_path, "beta", strict=True)["parent_id"] == "alpha"

    # 2) Corrupt in-place primary (same inode, truncated '{')
    prr.primary_path(tmp_path).write_bytes(b"{")
    with pytest.raises(pr.RegistryUnavailableError) as exc_info:
        pr.list_reserved_projects(tmp_path, strict=True)
    assert exc_info.value.kind == "corrupt_primary"
    assert pr.project_thread_partition(tmp_path) is None

    assert pr.reconcile_projects(tmp_path) == 0
    assert prr.primary_path(tmp_path).read_bytes() == exact_bytes
    assert prr.recovery_notice(tmp_path) == {"kind": "exact_registry_restored"}
    assert pr.project_thread_partition(tmp_path) == expected_chats

    # 3) Stale in-place primary (same inode, earlier revision where beta was still active)
    prr.primary_path(tmp_path).write_bytes(stale_rev2_bytes)
    with pytest.raises(pr.RegistryUnavailableError) as exc_info:
        pr.list_reserved_projects(tmp_path, strict=True)
    assert exc_info.value.kind == "stale_primary"
    assert pr.project_thread_partition(tmp_path) is None

    assert pr.reconcile_projects(tmp_path) == 0
    assert prr.primary_path(tmp_path).read_bytes() == exact_bytes
    assert pr.get_reserved_project(tmp_path, "beta", strict=True)["lifecycle"] == pr.PROJECT_TOMBSTONED
    assert prr.recovery_notice(tmp_path) == {"kind": "exact_registry_restored"}

    # Next ordinary save clears the restore notice.
    pr.update_project(tmp_path, "alpha", name="Alpha Third")
    assert prr.recovery_notice(tmp_path) is None


def test_stale_restore_across_reopen_and_optional_field_edits(tmp_path):
    """Same lineage + strictly lower revision must restore even when a tombstoned
    room was legitimately reopened with a new incarnation/generation and parent/content edits."""
    _init_profile(tmp_path, "profile-reopen")
    pr.create_project(tmp_path, name="Root", project_id="rootroom")
    first = pr.create_project(tmp_path, name="Phoenix", project_id="phoenix", parent_id="rootroom")
    pr.begin_project_deletion(tmp_path, "phoenix")
    pr.complete_project_deletion(tmp_path, "phoenix")
    stale_tombstoned_bytes = prr.primary_path(tmp_path).read_bytes()

    from ouroboros import project_management as pm

    # Reopen phoenix (active again, higher routing_generation) + edit name and resources.
    reopened = pm.reopen_project(tmp_path, "phoenix")
    assert reopened["lifecycle"] == pr.PROJECT_ACTIVE
    assert reopened["routing_generation"] > first["routing_generation"]
    pr.update_project(tmp_path, "phoenix", name="Phoenix Reborn")
    added = pm.add_project_resource(tmp_path, "phoenix", str(tmp_path / "extra-res"), "Extra")["resources"][-1]
    pm.add_project_resource(tmp_path, "phoenix", str(tmp_path / "drop-res"), "Drop")
    drop_id = [r["id"] for r in pm.list_project_resources(tmp_path, "phoenix") if r["label"] == "Drop"][0]
    pm.detach_project_resource(tmp_path, "phoenix", drop_id)
    assert added["label"] == "Extra"
    exact_reopened_bytes = prr.primary_path(tmp_path).read_bytes()

    # Roll primary back in-place to the tombstoned earlier revision.
    prr.primary_path(tmp_path).write_bytes(stale_tombstoned_bytes)
    with pytest.raises(pr.RegistryUnavailableError) as exc_info:
        pr.list_reserved_projects(tmp_path, strict=True)
    assert exc_info.value.kind == "stale_primary"

    assert pr.reconcile_projects(tmp_path) == 0
    assert prr.primary_path(tmp_path).read_bytes() == exact_reopened_bytes
    row = pr.get_reserved_project(tmp_path, "phoenix", strict=True)
    assert row["lifecycle"] == pr.PROJECT_ACTIVE
    assert row["name"] == "Phoenix Reborn"
    assert [r["label"] for r in pm.list_project_resources(tmp_path, "phoenix")] == ["Extra"]
    assert row["routing_generation"] == reopened["routing_generation"]


def test_crash_after_staging_with_missing_primary_never_restores_superseded_cert(tmp_path):
    _init_profile(tmp_path, "profile-crash")
    pr.create_project(tmp_path, name="One", project_id="one")
    committed_before = prr.committed_path(tmp_path).read_bytes()
    cert = json.loads(committed_before.decode("utf-8"))

    # Simulate an interrupted save: .staged holds rev+1, primary is missing.
    staged_payload = json.loads(cert["payload"])
    staged_payload["registry_revision"] = cert["revision"] + 1
    staged_text = json.dumps(staged_payload, ensure_ascii=False, indent=2)
    staged_env = {
        "format": prr.COMMITTED_FORMAT,
        "status": "staged",
        "identity": cert["identity"],
        "lineage": cert["lineage"],
        "revision": cert["revision"] + 1,
        "digest": prr._sha256_bytes(staged_text.encode("utf-8")),
        "mode": "save",
        "legacy_base_digest": "",
        "payload": staged_text,
    }
    prr.staged_path(tmp_path).write_text(json.dumps(staged_env), encoding="utf-8")
    prr.primary_path(tmp_path).unlink()

    with pytest.raises(pr.RegistryUnavailableError) as exc_info:
        pr.list_reserved_projects(tmp_path, strict=True)
    assert exc_info.value.kind == "ambiguous_staged_commit"

    outcome = prr.reconcile(tmp_path)
    assert outcome["status"] == "incomplete"
    assert outcome["reason"] == "ambiguous_staged_commit"
    assert not prr.primary_path(tmp_path).exists()


def test_in_flight_staged_matching_primary_settles_cleanly(tmp_path):
    _init_profile(tmp_path, "profile-settle")
    pr.create_project(tmp_path, name="One", project_id="one")
    cert = json.loads(prr.committed_path(tmp_path).read_text(encoding="utf-8"))

    # Simulate crash after Step 2 (staged + primary updated to rev+1, committed still rev).
    next_payload = json.loads(cert["payload"])
    next_payload["registry_revision"] = cert["revision"] + 1
    next_payload["projects"][0]["name"] = "One Updated"
    next_text = json.dumps(next_payload, ensure_ascii=False, indent=2)
    next_bytes = next_text.encode("utf-8")
    staged_env = {
        "format": prr.COMMITTED_FORMAT,
        "status": "staged",
        "identity": cert["identity"],
        "lineage": cert["lineage"],
        "revision": cert["revision"] + 1,
        "digest": prr._sha256_bytes(next_bytes),
        "mode": "save",
        "legacy_base_digest": "",
        "payload": next_text,
    }
    prr.staged_path(tmp_path).write_text(json.dumps(staged_env), encoding="utf-8")
    prr.primary_path(tmp_path).write_bytes(next_bytes)

    # Lockless strict reader observes the committed primary in flight.
    assert pr.get_reserved_project(tmp_path, "one", strict=True)["name"] == "One Updated"

    # Reconcile finishes promoting .committed + .seal and removes .staged.
    outcome = prr.reconcile(tmp_path)
    assert outcome["status"] == "settled_staged"
    assert outcome["revision"] == cert["revision"] + 1
    assert not prr.staged_path(tmp_path).exists()
    assert prr.seal_path(tmp_path).exists()


def test_legacy_downgrade_write_revokes_cert_and_prevents_resurrection_after_loss(tmp_path):
    """Both legacy downgrade+write paths:
      (A) old binary writes primary + touches .committed, then new reconcile runs before loss;
      (B) old binary writes primary + touches .committed, then primary is LOST before new reconcile.
    Neither path may ever activate the superseded certified copy."""
    # Case A: reconcile sees unproven primary -> does NOT overwrite primary, revokes cert.
    root_a = tmp_path / "case_a"
    _init_profile(root_a, "profile-a")
    pr.create_project(root_a, name="Old", project_id="old")
    downgraded = {
        "schema_version": 2,
        "projects": [
            {
                "id": "old",
                "name": "Old Edited By Legacy Binary",
                "chat_id": project_chat_id("old"),
                "lifecycle": "active",
                "routing_generation": 1,
            }
        ],
    }
    downgraded_bytes = json.dumps(downgraded, indent=2).encode("utf-8")
    prr.primary_path(root_a).write_bytes(downgraded_bytes)

    with pytest.raises(pr.RegistryUnavailableError) as exc_info:
        pr.list_reserved_projects(root_a, strict=True)
    assert exc_info.value.kind == "unproven_primary_chronology"

    outcome_a = prr.reconcile(root_a)
    assert outcome_a["status"] == "incomplete"
    assert outcome_a["reason"] == "unproven_primary_chronology"
    # Primary was NOT overwritten!
    assert prr.primary_path(root_a).read_bytes() == downgraded_bytes
    assert json.loads(prr.committed_path(root_a).read_text(encoding="utf-8"))["status"] == "revoked"

    # Subsequent loss of primary stays incomplete (cert is revoked).
    prr.primary_path(root_a).unlink()
    assert prr.reconcile(root_a)["status"] == "incomplete"
    assert not prr.primary_path(root_a).exists()

    # Case B: old binary writes primary AND calls projects.json.committed.touch(),
    # then primary is LOST before any new binary ever runs.
    root_b = tmp_path / "case_b"
    _init_profile(root_b, "profile-b")
    pr.create_project(root_b, name="Keep", project_id="keep")
    # Simulate old Viper's _mark_registry_committed -> committed.touch() advancing mtime_ns.
    c_path = prr.committed_path(root_b)
    st = os.stat(c_path)
    os.utime(c_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
    prr.primary_path(root_b).unlink()

    with pytest.raises(pr.RegistryUnavailableError) as exc_info:
        pr.list_reserved_projects(root_b, strict=True)
    assert exc_info.value.kind == "certificate_witness_changed"

    outcome_b = prr.reconcile(root_b)
    assert outcome_b["status"] == "incomplete"
    assert outcome_b["reason"] == "certificate_witness_changed"
    assert not prr.primary_path(root_b).exists()
    assert json.loads(c_path.read_text(encoding="utf-8"))["status"] == "revoked"
    revoked_b = json.loads(c_path.read_text(encoding="utf-8"))
    # Disputed bytes are retained as evidence, but a revoked witness never restores them.
    assert "keep" in revoked_b["disputed_payload"]
    assert len(revoked_b["disputed_digest"]) == 64
    assert prr.reconcile(root_b)["status"] == "incomplete"
    assert not prr.primary_path(root_b).exists()


def _old_binary_touch(root: pathlib.Path) -> None:
    # Exactly what 6ce894cd projects_registry._mark_registry_committed did on save and boot.
    path = prr.committed_path(root)
    before = os.stat(path).st_mtime_ns
    path.touch()
    if os.stat(path).st_mtime_ns == before:  # coarse filesystem clock
        os.utime(path, ns=(before, before + 1_000_000))


def test_old_binary_benign_touch_keeps_unchanged_room_through_reconcile_and_loss(tmp_path):
    _init_profile(tmp_path, "profile-touch")
    pr.create_project(tmp_path, name="Survivor", project_id="survivor")
    expected = prr.primary_path(tmp_path).read_bytes()
    _old_binary_touch(tmp_path)

    outcome = prr.reconcile(tmp_path)
    assert outcome["status"] == "ok" and outcome["reason"] == "witness_resealed"
    assert prr.primary_path(tmp_path).read_bytes() == expected
    assert json.loads(prr.committed_path(tmp_path).read_text(encoding="utf-8"))["status"] == "certified"
    assert [p["id"] for p in pr.list_reserved_projects(tmp_path, strict=True)] == ["survivor"]

    # Exact restore still works after the reseal (forward again with the new binary).
    prr.primary_path(tmp_path).unlink()
    assert prr.reconcile(tmp_path)["status"] == "restored"
    assert prr.primary_path(tmp_path).read_bytes() == expected
    pr.create_project(tmp_path, name="After", project_id="after")
    assert {p["id"] for p in pr.list_reserved_projects(tmp_path, strict=True)} == {"survivor", "after"}


def test_old_binary_touch_with_changed_primary_still_revokes_and_keeps_disputed_bytes(tmp_path):
    _init_profile(tmp_path, "profile-changed")
    pr.create_project(tmp_path, name="Orig", project_id="orig")
    certified = json.loads(prr.committed_path(tmp_path).read_text(encoding="utf-8"))
    changed = json.loads(prr.primary_path(tmp_path).read_text(encoding="utf-8"))
    changed["projects"][0]["name"] = "Edited By Old Binary"
    changed_bytes = json.dumps(changed, indent=2).encode("utf-8")
    prr.primary_path(tmp_path).write_bytes(changed_bytes)
    _old_binary_touch(tmp_path)

    outcome = prr.reconcile(tmp_path)
    assert outcome["status"] == "incomplete"
    assert prr.primary_path(tmp_path).read_bytes() == changed_bytes
    revoked = json.loads(prr.committed_path(tmp_path).read_text(encoding="utf-8"))
    assert revoked["status"] == "revoked"
    assert revoked["disputed_payload"] == certified["payload"]
    assert revoked["disputed_digest"] == certified["digest"]
    prr.primary_path(tmp_path).unlink()
    assert prr.reconcile(tmp_path)["status"] == "incomplete"
    assert not prr.primary_path(tmp_path).exists()


def test_matching_stale_primary_and_envelope_do_not_overrule_later_tombstone_seal(tmp_path):
    pr.create_project(tmp_path, name='Survivor', project_id='survivor')
    primary, copy = prr.primary_path(tmp_path), prr.committed_path(tmp_path)
    old_primary, old_copy = primary.read_bytes(), copy.read_bytes()
    pr.begin_project_deletion(tmp_path, 'survivor')
    pr.complete_project_deletion(tmp_path, 'survivor')
    primary.write_bytes(old_primary)
    copy.write_bytes(old_copy)
    assert prr.reconcile(tmp_path)['status'] == 'incomplete'
    with pytest.raises(pr.RegistryUnavailableError):
        pr.list_reserved_projects(tmp_path, strict=True)


def test_strict_read_crossing_a_certified_write_reobserves_instead_of_refusing(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from ouroboros.server_routing_context import _reserved_project_for_chat

    _init_profile(tmp_path, "profile-race")
    pr.create_project(tmp_path, name="Stable", project_id="stable")
    original = prr._read_envelope
    interleaved = False

    def finish_write_after_read(path, **kwargs):
        nonlocal interleaved
        result = original(path, **kwargs)
        if not interleaved and path == prr.committed_path(tmp_path):
            interleaved = True
            pr.create_project(tmp_path, name='Racer', project_id='racer')
        return result

    monkeypatch.setattr(prr, '_read_envelope', finish_write_after_read)
    routed = _reserved_project_for_chat(SimpleNamespace(DRIVE_ROOT=tmp_path), project_chat_id('stable'))
    assert interleaved and routed['id'] == 'stable'
    assert {p['id'] for p in pr.list_reserved_projects(tmp_path, strict=True)} == {'stable', 'racer'}


def test_mixed_read_that_persists_still_refuses(tmp_path, monkeypatch):
    _init_profile(tmp_path, "profile-persist")
    pr.create_project(tmp_path, name="Keep", project_id="keep")
    prr.primary_path(tmp_path).write_bytes(b'{"schema_version": 2, "projects": []}')
    with pytest.raises(pr.RegistryUnavailableError):
        pr.list_reserved_projects(tmp_path, strict=True)


def test_foreign_profile_certificate_is_rejected_and_never_restored(tmp_path):
    profile_a = tmp_path / "profile_a"
    profile_b = tmp_path / "profile_b"
    _init_profile(profile_a, "init-aaa")
    _init_profile(profile_b, "init-bbb")

    pr.create_project(profile_a, name="Secret A", project_id="secreta")
    # Copy profile_a's .committed and .seal into profile_b (primary absent).
    (profile_b / "state").mkdir(parents=True, exist_ok=True)
    c_bytes = prr.committed_path(profile_a).read_bytes()
    prr.committed_path(profile_b).write_bytes(c_bytes)
    # Even if an attacker recomputes .seal with profile_b's local committed stat,
    # the cert's bound profile identity ("init:init-aaa") mismatches "init:init-bbb"!
    seal = json.loads(prr.seal_path(profile_a).read_text(encoding="utf-8"))
    seal["committed"] = prr._file_identity_dict(prr.committed_path(profile_b))
    prr.seal_path(profile_b).write_text(json.dumps(seal), encoding="utf-8")

    with pytest.raises(pr.RegistryUnavailableError) as exc_info:
        pr.list_reserved_projects(profile_b, strict=True)
    assert exc_info.value.kind == "certificate_identity_mismatch"
    assert pr.project_thread_partition(profile_b) is None

    outcome = prr.reconcile(profile_b)
    assert outcome["status"] == "incomplete"
    assert outcome["reason"] == "certificate_identity_mismatch"
    assert not prr.primary_path(profile_b).exists()


def test_legacy_uncertified_profile_upgrades_and_protects_against_rollback(tmp_path):
    _init_profile(tmp_path, "profile-legacy")
    legacy_payload = {
        "schema_version": 2,
        "projects": [
            {
                "id": "legacy",
                "name": "Legacy Room",
                "chat_id": project_chat_id("legacy"),
                "origin": "user",
                "created_at": "2026-10-01T00:00:00+00:00",
                "lifecycle": "active",
                "routing_generation": 1,
                "working_dir": "",
                "working_dir_configured": False,
                "parent_id": "",
            }
        ],
    }
    legacy_bytes = json.dumps(legacy_payload, indent=2).encode("utf-8")
    p_path = prr.primary_path(tmp_path)
    p_path.parent.mkdir(parents=True, exist_ok=True)
    p_path.write_bytes(legacy_bytes)
    prr.committed_path(tmp_path).write_bytes(b"")  # legacy 0-byte witness

    # Ordinary strict reads still work before upgrade.
    assert pr.get_reserved_project(tmp_path, "legacy", strict=True)["name"] == "Legacy Room"

    # Real boot reconcile upgrades and certifies the legacy primary (also seeding cognition).
    assert pr.reconcile_projects(tmp_path) == 0
    assert prr.seal_path(tmp_path).exists()

    # Delete room, then roll primary back to pre-upgrade legacy bytes -> proven stale -> restores tombstone!
    pr.begin_project_deletion(tmp_path, "legacy")
    pr.complete_project_deletion(tmp_path, "legacy")
    tombstoned_bytes = p_path.read_bytes()
    p_path.write_bytes(legacy_bytes)

    with pytest.raises(pr.RegistryUnavailableError) as exc_info:
        pr.list_reserved_projects(tmp_path, strict=True)
    assert exc_info.value.kind == "stale_primary"

    assert pr.reconcile_projects(tmp_path) == 0
    assert p_path.read_bytes() == tombstoned_bytes
    assert pr.get_reserved_project(tmp_path, "legacy", strict=True)["lifecycle"] == pr.PROJECT_TOMBSTONED


@pytest.mark.parametrize('crash_at', ['projects.json', 'projects.json.committed', 'projects.json.seal'])
def test_legacy_first_upgrade_can_finish_after_interrupted_publication(tmp_path, monkeypatch, crash_at):
    path = prr.primary_path(tmp_path)
    path.parent.mkdir()
    path.write_text(json.dumps({'_schema_version': 1, 'projects': [{'id': 'kept', 'lifecycle': 'tombstoned'}]}))
    original = prr._atomic_write_synced

    def interrupted(target, raw):
        if target.name == crash_at:
            raise OSError('simulated shutdown')
        original(target, raw)

    with monkeypatch.context() as ctx:
        ctx.setattr(prr, '_atomic_write_synced', interrupted)
        with pytest.raises(OSError, match='simulated shutdown'):
            prr.reconcile(tmp_path)
    prr.reconcile(tmp_path)
    data, present = prr.read_primary(tmp_path)
    assert present and data['projects'] == [{'id': 'kept', 'lifecycle': 'tombstoned'}]
    assert data['_schema_version'] == 1 and 'schema_version' not in data
    assert data['registry_revision'] == 1 and not prr.staged_path(tmp_path).exists()
    expected = path.read_bytes()
    path.unlink()
    assert prr.reconcile(tmp_path)['restored'] and path.read_bytes() == expected


def test_known_row_markers_refreshed_and_tombstone_markers_removed(tmp_path):
    _init_profile(tmp_path, "profile-markers")
    pr.create_project(tmp_path, name="Active", project_id="act")
    pr.create_project(tmp_path, name="Closed", project_id="cls")
    act_dir = tmp_path / "projects" / "act"
    cls_dir = tmp_path / "projects" / "cls"
    act_dir.mkdir(parents=True, exist_ok=True)
    cls_dir.mkdir(parents=True, exist_ok=True)
    (cls_dir / ".project.json").write_text(json.dumps({"id": "cls", "name": "Closed"}), encoding="utf-8")
    pr.begin_project_deletion(tmp_path, "cls")
    pr.complete_project_deletion(tmp_path, "cls")

    assert pr.reconcile_projects(tmp_path) == 0
    assert json.loads((act_dir / ".project.json").read_text(encoding="utf-8"))["id"] == "act"
    assert not (cls_dir / ".project.json").exists()


def test_malformed_neighbor_preserved_across_certified_writes_and_reads(tmp_path):
    """Writing a healthy room preserves malformed routing fields on an unrelated neighbor."""
    _init_profile(tmp_path, "profile-neighbor")
    raw = {
        "schema_version": 2,
        "projects": [
            {
                "id": "healthy",
                "name": "Healthy",
                "chat_id": project_chat_id("healthy"),
                "origin": "user",
                "created_at": "2026-10-01T00:00:00+00:00",
                "lifecycle": "active",
                "routing_generation": 1,
                "working_dir": "",
            },
            {
                "id": "broken",
                "name": "Broken",
                "chat_id": project_chat_id("broken"),
                "origin": "user",
                "created_at": "2026-10-01T00:00:00+00:00",
                "lifecycle": "active",
                "routing_generation": "not-an-int",
                "working_dir": "",
            },
        ],
    }
    p_path = prr.primary_path(tmp_path)
    p_path.parent.mkdir(parents=True, exist_ok=True)
    p_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

    pr.reconcile_projects(tmp_path)
    updated = pr.update_project(tmp_path, "healthy", name="Healthy 2")
    assert updated["name"] == "Healthy 2"
    # Raw neighbor preserved verbatim!
    data, _ = prr.read_primary(tmp_path)
    broken_row = next(r for r in data["projects"] if r["id"] == "broken")
    assert broken_row["routing_generation"] == "not-an-int"


def test_removing_committed_bytes_forces_incomplete_and_invalidates_partition_cache(tmp_path):
    _init_profile(tmp_path, "profile-matrix")
    row = pr.create_project(tmp_path, name="Alpha", project_id="alpha")
    assert pr.project_thread_partition(tmp_path) == frozenset({row["chat_id"]})

    # Remove verified recovery bytes AND primary -> reconcile must stay incomplete.
    prr.primary_path(tmp_path).unlink()
    prr.committed_path(tmp_path).unlink()
    # Seal still exists as registry evidence.
    assert pr.project_thread_partition(tmp_path) is None
    outcome = prr.reconcile(tmp_path)
    assert outcome["status"] == "incomplete"
    assert not prr.primary_path(tmp_path).exists()
    with pytest.raises(pr.RegistryUnavailableError):
        pr.list_reserved_projects(tmp_path, strict=True)


def test_registry_unavailable_error_has_no_reason_attr_for_supervisor_classification():
    err = pr.RegistryUnavailableError("unavailable", kind="stale_primary")
    assert isinstance(err, ValueError)
    assert err.kind == "stale_primary"
    assert getattr(err, "reason", "project_routing_fence_lookup_failed") == "project_routing_fence_lookup_failed"


def test_late_minted_profile_identity_still_recovers_same_root_and_rejects_foreign_root_copy(tmp_path):
    """Writing projects.json before state.initialized.json exists binds to the root's
    canonical path+stat. Minting state.initialized.json later in normal lifetime must
    not break reads or exact recovery on the same root, while copying that root-bound
    cert to another directory is still rejected as foreign."""
    root_a = tmp_path / "root-a"
    root_b = tmp_path / "root-b"
    root_a.mkdir()
    root_b.mkdir()

    pr.create_project(root_a, name="Early", project_id="early")
    exact_bytes = prr.primary_path(root_a).read_bytes()

    # Copy root-bound cert+seal from root_a to root_b -> MUST be rejected as foreign!
    (root_b / "state").mkdir(parents=True, exist_ok=True)
    prr.committed_path(root_b).write_bytes(prr.committed_path(root_a).read_bytes())
    prr.seal_path(root_b).write_bytes(prr.seal_path(root_a).read_bytes())
    outcome_b = prr.reconcile(root_b)
    assert outcome_b["status"] == "incomplete"
    assert outcome_b["reason"] == "certificate_identity_mismatch"
    assert not prr.primary_path(root_b).exists()

    # Now mint state.initialized.json on root_a (normal first-use lifecycle) -> reads + recovery still work!
    _init_profile(root_a, "late-init-a")
    assert pr.get_reserved_project(root_a, "early", strict=True)["name"] == "Early"

    prr.primary_path(root_a).unlink()
    assert pr.reconcile_projects(root_a) == 0
    assert prr.primary_path(root_a).read_bytes() == exact_bytes
    assert json.loads(prr.committed_path(root_a).read_text(encoding="utf-8"))["identity"] == "init:late-init-a"


@pytest.mark.parametrize('remove_seal', [False, True])
def test_stamped_older_primary_without_commit_is_not_recognized_as_legacy(tmp_path, remove_seal):
    pr.create_project(tmp_path, 'former')
    before_close = prr.primary_path(tmp_path).read_bytes()
    pr.begin_project_deletion(tmp_path, 'former')
    pr.complete_project_deletion(tmp_path, 'former')
    prr.primary_path(tmp_path).write_bytes(before_close)
    prr.committed_path(tmp_path).unlink()
    if remove_seal:
        prr.seal_path(tmp_path).unlink()
    assert prr.reconcile(tmp_path)['status'] == 'incomplete'
    with pytest.raises(pr.RegistryUnavailableError):
        pr.list_reserved_projects(tmp_path, strict=True)
    assert not prr.committed_path(tmp_path).exists()


def test_fresh_named_api_scope_completion_keeps_journal_and_allows_first_project_creation(tmp_path, monkeypatch):
    """Real POST /api/tasks with an unregistered named project_id on a fresh profile:
    ordinary reads write nothing; task completion writes its journal and certifies an
    empty registry once (not per task); first Project creation then succeeds."""
    from types import SimpleNamespace
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from ouroboros import agent_task_pipeline, config
    from ouroboros.gateway.history import make_chat_history_endpoint
    from ouroboros.gateway.tasks import api_tasks_create
    from ouroboros.project_admission import project_scope_admission
    from supervisor import queue as sup_queue, workers as sup_workers

    data = tmp_path / "data"
    repo = tmp_path / "repo"
    (data / "memory").mkdir(parents=True)
    (data / "memory" / "identity.md").write_text("seed", encoding="utf-8")
    repo.mkdir()

    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setattr(sup_queue, "DRIVE_ROOT", data)
    monkeypatch.setattr(sup_queue, "PENDING", [])
    monkeypatch.setattr(sup_queue, "RUNNING", {})
    monkeypatch.setattr(sup_queue, "ADMISSION_RESERVATIONS", {})
    monkeypatch.setattr(sup_workers, "WORKERS", {0: SimpleNamespace(busy_task_id=None, reaping=False)})
    monkeypatch.setattr(sup_workers, "_WORKER_POOL_DISABLED_REASON", "")
    monkeypatch.setattr(sup_queue, "persist_queue_snapshot", lambda **_kw: True)

    # Verified ordinary reads on fresh profile must not write any registry files.
    assert pr.list_reserved_projects(data, strict=True) == []
    assert pr.reserved_project_chat_ids(data, strict=True) == set()
    assert pr.project_thread_partition(data) == frozenset()
    assert project_scope_admission(data, project_id="research-notes")["project"] is None
    assert pr.reconcile_projects(data) == 0
    assert not prr.primary_path(data).exists()
    assert not prr.committed_path(data).exists()
    assert not prr.seal_path(data).exists()

    app = Starlette(routes=[
        Route("/api/tasks", endpoint=api_tasks_create, methods=["POST"]),
        Route("/api/history", endpoint=make_chat_history_endpoint(data), methods=["GET"]),
    ])
    app.state.drive_root = data
    app.state.repo_dir = repo
    client = TestClient(app)

    hist_fresh = client.get("/api/history")
    assert hist_fresh.status_code == 200
    assert not prr.primary_path(data).exists()

    resp = client.post("/api/tasks", json={"description": "Summarize field findings", "project_id": "research-notes"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True and body["status"] == "scheduled"
    assert len(sup_queue.PENDING) == 1
    admitted = sup_queue.PENDING[0]
    assert admitted["project_id"] == "research-notes"
    assert admitted["_project_admission"]["project"] is None
    assert not prr.primary_path(data).exists()

    # Real pooled task completion writes the named-scope journal and certifies empty rev 1 once.
    pending_events = []
    env = SimpleNamespace(drive_root=pathlib.Path(admitted["drive_root"]))
    agent_task_pipeline._record_project_letters_home(
        env, admitted, {"execution": {"status": "ok"}}, pending_events,
    )
    journal = data / "projects" / "research-notes" / "journal.jsonl"
    assert journal.is_file()
    rows = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any("Summarize field findings" in r.get("text", "") and r.get("kind") == "done" for r in rows)

    assert prr.primary_path(data).exists() and prr.committed_path(data).exists() and prr.seal_path(data).exists()
    certified_bytes = prr.primary_path(data).read_bytes()
    certified_data, present = prr.read_primary(data)
    assert present is True and certified_data["projects"] == [] and certified_data["registry_revision"] == 1
    assert pr.list_reserved_projects(data, strict=True) == []
    assert pr.project_thread_partition(data) == frozenset()
    hist_after = client.get("/api/history")
    assert hist_after.status_code == 200
    assert hist_after.json().get("registry_unavailable") is not True

    # Second named-scope task and subsequent journal writes must NOT rewrite projects.json.
    save_calls = []
    orig_save = prr.save
    monkeypatch.setattr(prr, "save", lambda *a, **kw: (save_calls.append(1), orig_save(*a, **kw))[1])

    resp2 = client.post("/api/tasks", json={"description": "Second scope run", "project_id": "other-notes"})
    assert resp2.status_code == 200, resp2.text
    admitted2 = sup_queue.PENDING[-1]
    agent_task_pipeline._record_project_letters_home(
        SimpleNamespace(drive_root=pathlib.Path(admitted2["drive_root"])),
        admitted2, {"execution": {"status": "ok"}}, [],
    )
    assert (data / "projects" / "other-notes" / "journal.jsonl").is_file()
    assert save_calls == []
    assert prr.primary_path(data).read_bytes() == certified_bytes

    # Owner's actual first Project creation succeeds cleanly without resurrecting named scopes.
    monkeypatch.setattr(prr, "save", orig_save)
    first = pr.create_project(data, "first-room", name="First Room")
    assert first["created"] is True
    assert [p["id"] for p in pr.list_reserved_projects(data, strict=True)] == ["first-room"]
    assert prr.read_primary(data)[0]["registry_revision"] == 2
    # Even registering a real room with the same id later works cleanly.
    promoted = pr.create_project(data, "research-notes", name="Research Notes")
    assert promoted["created"] is True
    assert {p["id"] for p in pr.list_reserved_projects(data, strict=True)} == {"first-room", "research-notes"}


def test_fresh_shelf_writers_certify_once_and_workspace_shelf_writes_nothing(tmp_path, monkeypatch):
    from ouroboros import config, knowledge
    from ouroboros.tools import project_journal
    from ouroboros.tools.registry import ToolContext

    # 1) Workspace-derived proj_* shelf writes NO registry files on a fresh root.
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", ws_root)
    project_journal.append_journal_milestone("proj_deadbeef1234", "done", "workspace run")
    assert (ws_root / "projects" / "proj_deadbeef1234" / "journal.jsonl").is_file()
    assert not prr.primary_path(ws_root).exists()
    assert pr.list_reserved_projects(ws_root, strict=True) == []

    # 2) Knowledge write to a named non-room scope certifies empty registry once.
    kb_root = tmp_path / "kb"
    kb_root.mkdir()
    addr = knowledge.resolve_knowledge_address(kb_root, "facts", "project:kb-notes")
    res = knowledge.write_knowledge_note(addr, "# Facts\n\nhello\n", mode="overwrite")
    assert res.ok is True
    assert prr.primary_path(kb_root).exists()
    assert pr.list_reserved_projects(kb_root, strict=True) == []
    assert pr.create_project(kb_root, "real-kb")["created"] is True

    # 3) Workpad write to a named non-room scope certifies empty registry once.
    wp_root = tmp_path / "wp"
    wp_root.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", wp_root)
    ctx = ToolContext(repo_dir=tmp_path, drive_root=wp_root, project_id="wp-notes")
    out = project_journal._workpad_write(ctx, "working notes")
    assert out.startswith("OK:")
    assert prr.primary_path(wp_root).exists()
    assert pr.list_reserved_projects(wp_root, strict=True) == []
    assert pr.create_project(wp_root, "real-wp")["created"] is True


def test_legacy_named_shelf_and_pending_history_stay_protected_against_shelf_writes(tmp_path, monkeypatch):
    from ouroboros import config, dialogue_store as ds
    from ouroboros.tools import knowledge as knowledge_tool, project_journal
    from ouroboros.tools.registry import ToolContext

    # A) Legacy named shelf without a registry stays unavailable and inert (no resurrection, no empty cert).
    from types import SimpleNamespace
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from ouroboros.gateway.tasks import api_tasks_create
    from supervisor import queue as sup_queue, workers as sup_workers

    legacy_root = tmp_path / "legacy"
    repo = tmp_path / "repo"
    repo.mkdir()
    (legacy_root / "projects" / "legacy-room").mkdir(parents=True)
    monkeypatch.setattr(sup_queue, "DRIVE_ROOT", legacy_root)
    monkeypatch.setattr(sup_workers, "WORKERS", {0: SimpleNamespace(busy_task_id=None, reaping=False)})
    monkeypatch.setattr(sup_workers, "_WORKER_POOL_DISABLED_REASON", "")
    app = Starlette(routes=[Route("/api/tasks", endpoint=api_tasks_create, methods=["POST"])])
    app.state.drive_root = legacy_root
    app.state.repo_dir = repo
    resp_legacy = TestClient(app).post("/api/tasks", json={"description": "blocked", "project_id": "new-scope"})
    assert resp_legacy.status_code == 409
    assert not (legacy_root / "projects" / "new-scope").exists()
    assert prr.ensure_empty_registry_for_shelf(legacy_root, "new-scope") is False
    assert not prr.primary_path(legacy_root).exists()
    assert pr.reconcile_projects(legacy_root) == 0
    assert not prr.primary_path(legacy_root).exists()
    with pytest.raises(pr.RegistryUnavailableError) as exc_info:
        pr.list_reserved_projects(legacy_root, strict=True)
    assert exc_info.value.kind == "missing_with_evidence"
    with pytest.raises(pr.RegistryUnavailableError):
        pr.create_project(legacy_root, "first-room")

    # B) Pending chat history import refuses creating a brand-new ambiguous named shelf.
    pending_root = tmp_path / "pending"
    chat_log = pending_root / ds.LIVE_REL["chat"]
    chat_log.parent.mkdir(parents=True)
    chat_log.write_text('{"ts":"2026-12-01T00:00:00+00:00","chat_id":1,"text":"hi"}\n', encoding="utf-8")
    monkeypatch.setattr(config, "DATA_DIR", pending_root)

    with pytest.raises(pr.RegistryUnavailableError) as exc_pending:
        project_journal.append_journal_milestone("research-notes", "done", "should wait")
    assert exc_pending.value.kind == "history_import_pending"
    assert not (pending_root / "projects" / "research-notes").exists()
    assert not prr.primary_path(pending_root).exists()

    ctx = ToolContext(repo_dir=tmp_path, drive_root=pending_root, project_id="research-notes")
    kb_out = knowledge_tool._knowledge_write(ctx, "facts", "# Facts\n\nhello\n")
    assert "TOOL_ERROR" in kb_out
    assert not (pending_root / "projects" / "research-notes").exists()
    assert not prr.primary_path(pending_root).exists()


def test_first_creation_crash_after_staging_settles_on_boot_without_weakening_conflicts(tmp_path):
    """If a fresh install stops after writing rev-1 .staged before primary projects.json,
    reconcile() settles the exact staged intent on boot; foreign identity, conflicting local
    evidence, and later-revision or legacy-base staged crashes stay ambiguous."""
    from ouroboros import dialogue_store as ds

    # 1) Clean same-profile first creation interrupted before primary write settles on boot.
    fresh = tmp_path / "fresh_crash"
    _init_profile(fresh, "profile-first-create")
    # Build an exact rev-1 registry payload by saving once on a reference profile, then deleting primary/committed/seal.
    pr.create_project(fresh, name="Alpha", project_id="alpha")
    exact_bytes = prr.primary_path(fresh).read_bytes()
    exact_text = exact_bytes.decode("utf-8")
    exact_obj = json.loads(exact_text)
    staged_env = {
        "format": prr.COMMITTED_FORMAT,
        "status": "staged",
        "identity": "init:profile-first-create",
        "lineage": exact_obj["registry_lineage"],
        "revision": 1,
        "digest": prr._sha256_bytes(exact_bytes),
        "mode": "save",
        "legacy_base_digest": "",
        "payload": exact_text,
    }
    prr.primary_path(fresh).unlink()
    prr.committed_path(fresh).unlink()
    prr.seal_path(fresh).unlink()
    prr.staged_path(fresh).write_text(json.dumps(staged_env), encoding="utf-8")

    # Unlocked strict reads refuse before boot reconcile settles it.
    with pytest.raises(pr.RegistryUnavailableError) as exc_info:
        pr.list_reserved_projects(fresh, strict=True)
    assert exc_info.value.kind == "ambiguous_staged_commit"

    # Boot reconcile settles the first-creation intent cleanly.
    assert pr.reconcile_projects(fresh) == 0
    assert prr.primary_path(fresh).read_bytes() == exact_bytes
    assert not prr.staged_path(fresh).exists()
    assert prr.seal_path(fresh).exists()
    assert pr.get_reserved_project(fresh, "alpha", strict=True)["name"] == "Alpha"
    # Subsequent writes advance normally on the settled lineage.
    pr.create_project(fresh, name="Beta", project_id="beta")
    assert pr.get_reserved_project(fresh, "beta", strict=True)["name"] == "Beta"

    # 2) Negative controls: conflicting evidence, non-empty legacy_base_digest, or foreign identity stay ambiguous.
    for case_name, setup_fn in [
        ("foreign_identity", lambda r, env: {**env, "identity": "init:other-profile"}),
        ("legacy_base_present", lambda r, env: {**env, "legacy_base_digest": "a" * 64}),
        ("bindings_conflict", lambda r, env: (prr.bindings_path(r).write_text(json.dumps({"bindings": {"t1": {"project_id": "alpha"}}}), encoding="utf-8"), env)[1]),
        ("shelf_conflict", lambda r, env: ((r / "projects" / "alpha").mkdir(parents=True, exist_ok=True), env)[1]),
        ("dialogue_conflict", lambda r, env: (ds.append(r, "chat", {"ts": "2026-12-16T00:00:00Z", "chat_id": project_chat_id("alpha"), "source": "web", "direction": "in", "text": "hi"}), env)[1]),
        ("pending_import_conflict", lambda r, env: ((r / "logs").mkdir(parents=True, exist_ok=True), (r / "logs" / "chat.jsonl").write_text('{"chat_id":1,"text":"hi"}\n', encoding="utf-8"), env)[2]),
    ]:
        bad_root = tmp_path / case_name
        _init_profile(bad_root, "profile-first-create")
        bad_env = setup_fn(bad_root, dict(staged_env))
        prr.staged_path(bad_root).parent.mkdir(parents=True, exist_ok=True)
        prr.staged_path(bad_root).write_text(json.dumps(bad_env), encoding="utf-8")
        outcome = prr.reconcile(bad_root)
        assert outcome["status"] == "incomplete", case_name
        assert outcome["reason"] == "ambiguous_staged_commit", case_name
        assert not prr.primary_path(bad_root).exists(), case_name


def test_first_creation_write_crash_recovers_on_retry_while_get_stays_passive(tmp_path, monkeypatch):
    """An interrupted first POST /api/projects after .staged sync leaves GET passive (503)
    while an ordinary POST retry reuses the same id or appends a different id without reconcile."""
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from starlette.applications import Starlette
    from ouroboros.gateway import projects as gw_projects
    from ouroboros.gateway import _helpers as gw_helpers

    root = tmp_path / "retry_create"
    _init_profile(root, "profile-retry-create")
    repo = tmp_path / "repo"
    repo.mkdir()

    real_atomic = prr._atomic_write_synced

    def fail_first_primary(target, raw):
        if pathlib.Path(target) == prr.primary_path(root):
            raise OSError("simulated ENOSPC before primary write")
        return real_atomic(target, raw)

    monkeypatch.setattr(prr, "_atomic_write_synced", fail_first_primary)
    app = Starlette(routes=[Route("/api/projects", endpoint=gw_projects.api_projects_list, methods=["GET"]),
                            Route("/api/projects", endpoint=gw_projects.api_projects_create, methods=["POST"])])
    for mod in (gw_helpers, gw_projects):
        monkeypatch.setattr(mod, "request_drive_root", lambda _req: root)
        monkeypatch.setattr(mod, "request_repo_dir", lambda _req: repo)
    client = TestClient(app, raise_server_exceptions=False)
    assert client.post("/api/projects", json={"id": "alpha", "name": "Alpha"}).status_code == 500
    assert prr.staged_path(root).exists() and not prr.primary_path(root).exists()
    get_resp = client.get("/api/projects")  # GET stays passive and fails closed.
    assert get_resp.status_code == 500
    assert prr.staged_path(root).exists() and not prr.primary_path(root).exists()
    monkeypatch.setattr(prr, "_atomic_write_synced", real_atomic)
    beta_resp = client.post("/api/projects", json={"id": "beta", "name": "Beta"})
    assert beta_resp.status_code == 200 and beta_resp.json()["project"]["id"] == "beta"
    assert pr.get_reserved_project(root, "alpha", strict=True)["name"] == "Alpha"
    assert pr.get_reserved_project(root, "beta", strict=True)["name"] == "Beta"
    alpha_retry = client.post("/api/projects", json={"id": "alpha", "name": "Alpha"})
    assert alpha_retry.status_code == 200 and alpha_retry.json()["project"]["name"] == "Alpha"
    root2 = tmp_path / "retry_same"
    _init_profile(root2, "profile-retry-same")
    for mod in (gw_helpers, gw_projects):
        monkeypatch.setattr(mod, "request_drive_root", lambda _req: root2)
    monkeypatch.setattr(prr, "_atomic_write_synced", lambda t, r: (_ for _ in ()).throw(OSError("ENOSPC"))
                        if pathlib.Path(t) == prr.primary_path(root2) else real_atomic(t, r))
    assert client.post("/api/projects", json={"id": "gamma", "name": "Gamma"}).status_code == 500
    monkeypatch.setattr(prr, "_atomic_write_synced", real_atomic)
    same_retry = client.post("/api/projects", json={"id": "gamma", "name": "Gamma"})
    assert same_retry.status_code == 200
    assert same_retry.json()["project"]["name"] == "Gamma"
    assert pr.create_project(root2, "gamma")["created"] is False
