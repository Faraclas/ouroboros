"""Consumer proofs around recovery. Every destructive step targets a disposable profile."""
import pytest

from ouroboros import evidence_packer, maintenance, memory_index, project_cleanup, projects_registry as registry
from ouroboros.project_admission import expected_project_matches, project_incarnation, reserved_project_for_chat
from tests.test_observability_retention import _seed_packed_task, _write_fresh_queue_snapshot


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv('OUROBOROS_DATA_DIR', str(tmp_path))
    return tmp_path


def _seed(root):
    live = registry.create_project(root, 'Alpha')
    closed = registry.create_project(root, 'Beta')
    for row in [live, closed]:
        store = root / 'projects' / row['id']
        store.mkdir(parents=True, exist_ok=True)
        (store / 'workpad.md').write_text(f"{row['id']} quokkamarker", encoding='utf-8')
    primary = registry._registry_path(root)
    old = primary.read_bytes()
    registry.begin_project_deletion(root, closed['id'])
    registry.complete_project_deletion(root, closed['id'])
    return live, closed, old, primary


def test_main_routing_reports_outage_instead_of_exposing_unclassified_rooms(root):
    from ouroboros.server_routing_context import _decision_turn_metadata
    from tests.test_project_routing_v664 import _ctx

    _, _, _, primary = _seed(root)
    primary.unlink()
    result = _decision_turn_metadata(_ctx(root), 1, 'main-outage', {})['main_routing_manifest']
    assert result['omissions']['project_registry_unavailable']
    assert result['omissions']['projects'] is None
    assert not result['projects'] and not result['recent_canonical_dialogue']
    assert not primary.exists()


def _statuses(root):
    return {h.doc_key: h.status for h in memory_index.search_memory(root, 'quokkamarker').hits}


def _damage(path, damage, stale):
    if damage == 'lost':
        path.unlink()
    else:
        path.write_bytes(stale if damage == 'stale' else b'{')


@pytest.mark.parametrize('damage', ['lost', 'corrupt', 'stale'])
def test_exact_recovery_through_consumers(root, damage):
    live, closed, stale, primary = _seed(root)
    committed = primary.read_bytes()
    before = _statuses(root)
    assert before == {'workpad:alpha': 'ACTIVE', 'workpad:beta': 'CLOSED', 'closure_brief:beta': 'CLOSED'}
    _damage(primary, damage, stale)
    registry.reconcile_projects(root)
    assert primary.read_bytes() == committed
    assert _statuses(root) == before
    for row, active in [(live, True), (closed, False)]:
        restored = reserved_project_for_chat(root, row['chat_id'])
        expected = {'_expected_project': {'id': row['id'], 'incarnation': project_incarnation(row)}}
        assert expected_project_matches(restored, expected) is active
        assert (root / 'projects' / row['id'] / 'workpad.md').read_text() == f"{row['id']} quokkamarker"
    with pytest.raises(ValueError, match='permanently reserved'):
        registry.create_project(root, closed['id'])


@pytest.mark.parametrize('damage', ['lost', 'corrupt', 'stale'])
def test_unverified_primary_does_not_authorize_consumers(root, damage):
    live, closed, stale, primary = _seed(root)
    _statuses(root)
    indexed = memory_index.index_path(root).read_bytes()
    _damage(primary, damage, stale)
    for read_or_write in [lambda: reserved_project_for_chat(root, closed['chat_id']),
                          lambda: registry.bind_task_to_project(root, 'task-1', closed['id'], origin={'absent': 'system'}),
                          lambda: project_cleanup.cleanup_plan(root, live['id']),
                          lambda: registry.create_project(root, 'new')]:
        with pytest.raises((OSError, ValueError)):
            read_or_write()
    with pytest.raises(memory_index.ProjectIndexUnavailable):
        _statuses(root)
    assert memory_index.index_path(root).read_bytes() == indexed
    if damage == 'lost':
        assert not primary.exists()
    else:
        assert primary.read_bytes() == (stale if damage == 'stale' else b'{')


@pytest.mark.parametrize('damage', ['lost', 'corrupt', 'stale'])
def test_retention_waits_for_authority_then_prunes_only_closed(root, damage):
    live, closed, stale, primary = _seed(root)
    _write_fresh_queue_snapshot(root)
    for row in [live, closed]:
        _seed_packed_task(root, 'task-' + row['id'], age_days=25, project_id=row['id'])
    evidence_packer.run_pass(root)
    packs = root / 'observability' / 'packs'
    def retained():
        return {p.stem for p in packs.glob('*.xz')}
    assert retained() == {'task-alpha', 'task-beta'}
    _damage(primary, damage, stale)
    maintenance.run_job(root, 'observability_retention')
    assert retained() == {'task-alpha', 'task-beta'}
    registry.reconcile_projects(root)
    maintenance.run_job(root, 'observability_retention')
    assert retained() == {'task-alpha'}


def _init_profile(root: pathlib.Path, init_id: str) -> None:
    import json
    from supervisor import state_initialization
    path = state_initialization.witness_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": 1, "initialization_id": init_id, "phase": "complete"}), encoding="utf-8")


def test_first_creation_sourced_post_recovers_on_retry_without_resourcing_or_recloning(tmp_path, monkeypatch):
    import pathlib
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from ouroboros import project_registry_recovery as prr, project_sources
    from ouroboros.gateway import _helpers as gw_helpers, projects as gw_projects

    real_atomic = prr._atomic_write_synced
    root_ws = tmp_path / "ws_create"
    _init_profile(root_ws, "profile-ws")
    ws_repo = tmp_path / "sys_repo"
    ws_repo.mkdir()
    for mod in (gw_helpers, gw_projects):
        monkeypatch.setattr(mod, "request_drive_root", lambda _req, r=root_ws: r)
        monkeypatch.setattr(mod, "request_repo_dir", lambda _req, r=ws_repo: r)
    monkeypatch.setattr("ouroboros.subagent_worktrees.provision_genesis_project",
                        lambda **kw: type("H", (), {"path": tmp_path / f"genesis_{kw['task_id']}", "base_sha": "a" * 40})())
    monkeypatch.setattr(prr, "_atomic_write_synced", lambda t, r: (_ for _ in ()).throw(OSError("ENOSPC"))
                        if pathlib.Path(t) == prr.primary_path(root_ws) else real_atomic(t, r))
    app = Starlette(routes=[
        Route("/api/projects", endpoint=gw_projects.api_projects_list, methods=["GET"]),
        Route("/api/projects", endpoint=gw_projects.api_projects_create, methods=["POST"]),
        Route("/api/projects/from_task", endpoint=gw_projects.api_project_from_task, methods=["POST"]),
    ])
    client = TestClient(app)
    assert client.post("/api/projects", json={"id": "gen", "name": "Gen", "with_workspace": True}).status_code == 500
    assert client.get("/api/projects").status_code == 500
    monkeypatch.setattr(prr, "_atomic_write_synced", real_atomic)
    assert client.post("/api/projects", json={"id": "gen", "name": "Gen", "git_url": "https://example.invalid/x.git"}).status_code == 409
    retried = client.post("/api/projects", json={"id": "gen", "name": "Gen", "with_workspace": True})
    assert retried.status_code == 200, retried.text
    proj = retried.json()["project"]
    assert proj["provenance"] == "genesis" and proj["working_dir"].endswith("genesis_project_gen")
    assert "pending_source" not in proj
    assert client.post("/api/projects", json={"id": "gen", "name": "Gen", "with_workspace": True}).status_code == 409

    root_git = tmp_path / "git_create"
    _init_profile(root_git, "profile-git")
    for mod in (gw_helpers, gw_projects):
        monkeypatch.setattr(mod, "request_drive_root", lambda _req, r=root_git: r)
    cloned_dir = tmp_path / "cloned_proj"
    cloned_dir.mkdir()
    clone_calls = []

    def _fake_clone(url, raw_id=""):
        clone_calls.append((url, raw_id))
        return str(cloned_dir), "", ""

    monkeypatch.setattr(project_sources, "clone_project_repo", _fake_clone)
    monkeypatch.setattr(prr, "_atomic_write_synced", lambda t, r: (_ for _ in ()).throw(OSError("ENOSPC"))
                        if pathlib.Path(t) == prr.primary_path(root_git) else real_atomic(t, r))
    assert client.post("/api/projects", json={"id": "cproj", "name": "CProj", "git_url": "https://example.invalid/repo.git"}).status_code == 500
    assert len(clone_calls) == 1
    monkeypatch.setattr(prr, "_atomic_write_synced", real_atomic)
    retried_git = client.post("/api/projects", json={"id": "cproj", "name": "CProj", "git_url": "https://example.invalid/repo.git"})
    assert retried_git.status_code == 200, retried_git.text
    assert len(clone_calls) == 1
    cproj = retried_git.json()["project"]
    assert cproj["provenance"] == "cloned" and cproj["working_dir"] == str(cloned_dir)
    assert "pending_source" not in cproj

    # 3. Intervening Location edit after rev-1 .staged recovery prevents stale clone retry from misclassifying replacement.
    from ouroboros import project_cleanup, project_management
    root_loc = tmp_path / "git_loc_edit"
    _init_profile(root_loc, "profile-loc")
    for mod in (gw_helpers, gw_projects):
        monkeypatch.setattr(mod, "request_drive_root", lambda _req, r=root_loc: r)
    orig_clone = tmp_path / "orig_clone"
    orig_clone.mkdir()
    replacement_dir = tmp_path / "owner_replacement"
    replacement_dir.mkdir()
    clone_calls.clear()
    monkeypatch.setattr(project_sources, "clone_project_repo", lambda url, raw_id="": (clone_calls.append(url) or str(orig_clone), "", ""))
    monkeypatch.setattr(prr, "_atomic_write_synced", lambda t, r: (_ for _ in ()).throw(OSError("ENOSPC"))
                        if pathlib.Path(t) == prr.primary_path(root_loc) else real_atomic(t, r))
    assert client.post("/api/projects", json={"id": "c-loc", "name": "CLoc", "git_url": "https://example.invalid/r2.git"}).status_code == 500
    monkeypatch.setattr(prr, "_atomic_write_synced", real_atomic)
    prr.reconcile(root_loc)
    loc_before = project_management.project_location(registry.get_project(root_loc, "c-loc", strict=True))
    project_management.update_project_location(root_loc, "c-loc", working_dir=str(replacement_dir),
                                               expected_location=loc_before, system_repo_dir=ws_repo)
    assert client.post("/api/projects", json={"id": "c-loc", "name": "CLoc", "git_url": "https://example.invalid/r2.git"}).status_code == 409
    assert len(clone_calls) == 1
    assert not any(t.get("path") == str(replacement_dir) and t.get("origin") == "cloned"
                   for t in project_cleanup.cleanup_plan(root_loc, "c-loc", system_repo_dir=ws_repo).get("targets", []))

    # 4. Concurrent Location B edit between attach match and completion refuses with 409 without stamping B.
    root_race = tmp_path / "attach_race"
    _init_profile(root_race, "profile-race")
    folder_a, folder_b = tmp_path / "folder_a", tmp_path / "folder_b"
    folder_a.mkdir()
    folder_b.mkdir()
    for mod in (gw_helpers, gw_projects):
        monkeypatch.setattr(mod, "request_drive_root", lambda _req, r=root_race: r)
    monkeypatch.setattr(prr, "_atomic_write_synced", lambda t, r: (_ for _ in ()).throw(OSError("ENOSPC"))
                        if pathlib.Path(t) == prr.primary_path(root_race) else real_atomic(t, r))
    assert client.post("/api/projects", json={"id": "att-r", "name": "AttR", "path": str(folder_a)}).status_code == 500
    monkeypatch.setattr(prr, "_atomic_write_synced", real_atomic)
    from ouroboros import workspace_admission as wa
    real_validate = wa.validate_workspace_root
    raced = []

    def _race_validate(path, **kw):
        res = real_validate(path, **kw)
        if not raced and str(res) == str(folder_a.resolve()):
            raced.append(True)
            loc = project_management.project_location(registry.get_project(root_race, "att-r", strict=True))
            project_management.update_project_location(root_race, "att-r", working_dir=str(folder_b),
                                                       expected_location=loc, system_repo_dir=ws_repo)
        return res

    monkeypatch.setattr(wa, "validate_workspace_root", _race_validate)
    race_resp = client.post("/api/projects", json={"id": "att-r", "name": "AttR", "path": str(folder_a)})
    assert race_resp.status_code == 409 and raced == [True], race_resp.text
    after_b = registry.get_project(root_race, "att-r", strict=True)
    assert after_b["working_dir"] == str(folder_b.resolve()) and not after_b.get("provenance") and not after_b.get("trusted_at")
    monkeypatch.setattr(wa, "validate_workspace_root", real_validate)

    # 5. Post-bind with_workspace interruption (folder + genesis_producer bound before provenance) finishes cleanly without re-provisioning.
    root_postbind = tmp_path / "post_bind"
    _init_profile(root_postbind, "profile-postbind")
    for mod in (gw_helpers, gw_projects):
        monkeypatch.setattr(mod, "request_drive_root", lambda _req, r=root_postbind: r)
    gen_dir = tmp_path / "gen_postbind"
    gen_dir.mkdir()
    gen_calls = []
    registry.create_project(root_postbind, "pb", name="PB", pending_source={"kind": "with_workspace"})
    registry.update_project(root_postbind, "pb", working_dir=str(gen_dir),
                            extra_observation={"id": "obs-gen", "path": str(gen_dir), "recorded_at": "2026-12-16T00:00:00+00:00",
                                               "source": "genesis_producer", "origin": "project_created", "base_sha": "a" * 40})
    monkeypatch.setattr("ouroboros.subagent_worktrees.provision_genesis_project",
                        lambda **kw: gen_calls.append(kw) or type("H", (), {"path": tmp_path / "unused", "base_sha": "b" * 40})())
    pb_resp = client.post("/api/projects", json={"id": "pb", "name": "PB", "with_workspace": True})
    assert pb_resp.status_code == 200 and gen_calls == [], pb_resp.text
    pb_proj = pb_resp.json()["project"]
    assert pb_proj["provenance"] == "genesis" and pb_proj["working_dir"] == str(gen_dir) and "pending_source" not in pb_proj


def test_conversion_door_first_create_staged_recovers_on_retry(tmp_path, monkeypatch):
    import pathlib
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from ouroboros import project_placement as pp, project_registry_recovery as prr
    from ouroboros.gateway import _helpers as gw_helpers, projects as gw_projects
    from ouroboros.task_results import write_task_result

    real_atomic = prr._atomic_write_synced
    root = tmp_path / "conv_http"
    _init_profile(root, "profile-conv")
    write_task_result(root, "t-conv", "done", chat_id=1)
    for mod in (gw_helpers, gw_projects):
        monkeypatch.setattr(mod, "request_drive_root", lambda _req, r=root: r)
    monkeypatch.setattr(gw_projects, "_owner_task_origin", lambda _r, tid: {"absent": "system"})
    monkeypatch.setattr("ouroboros.project_handoff.enqueue_project_handoff", lambda *_a, **_k: {"status": "ok"})
    monkeypatch.setattr(prr, "_atomic_write_synced", lambda t, r: (_ for _ in ()).throw(OSError("ENOSPC"))
                        if pathlib.Path(t) == prr.primary_path(root) else real_atomic(t, r))
    client = TestClient(Starlette(routes=[
        Route("/api/projects/from_task", endpoint=gw_projects.api_project_from_task, methods=["POST"]),
    ]))
    assert client.post("/api/projects/from_task", json={"task_id": "t-conv", "id": "conv-a", "name": "Conv A"}).status_code == 500
    assert prr.staged_path(root).exists() and not prr.primary_path(root).exists()
    monkeypatch.setattr(prr, "_atomic_write_synced", real_atomic)
    retried = client.post("/api/projects/from_task", json={"task_id": "t-conv", "id": "conv-a", "name": "Conv A"})
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "delivered" and registry.project_id_for_task(root, "t-conv", strict=True) == "conv-a"

    root2 = tmp_path / "conv_placement"
    _init_profile(root2, "profile-conv-2")
    monkeypatch.setattr(prr, "_atomic_write_synced", lambda t, r: (_ for _ in ()).throw(OSError("ENOSPC"))
                        if pathlib.Path(t) == prr.primary_path(root2) else real_atomic(t, r))
    basis = pp.placement_basis(root2, "t-move", "conv-b")
    with pytest.raises(OSError):
        pp.move_task_to_project(root2, "t-move", "conv-b", name="Conv B", origin={"absent": "system"},
                                basis=basis, running={}, pending=[])
    monkeypatch.setattr(prr, "_atomic_write_synced", real_atomic)
    basis2 = pp.placement_basis(root2, "t-move", "conv-b")
    res = pp.move_task_to_project(root2, "t-move", "conv-b", name="Conv B", origin={"absent": "system"},
                                  basis=basis2, running={}, pending=[])
    assert res["status"] == "delivered" and registry.project_id_for_task(root2, "t-move", strict=True) == "conv-b"


def test_fresh_clone_location_race_and_incomplete_genesis_and_public_row_stripping(tmp_path, monkeypatch):
    import subprocess
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from ouroboros import project_footprint as fp, project_management as pm, project_registry_recovery as prr
    from ouroboros.gateway import _helpers as gw_helpers, projects as gw_projects

    root = tmp_path / "race_fresh"
    _init_profile(root, "profile-race")
    repo_dir = tmp_path / "sys_repo"
    repo_dir.mkdir()
    for mod in (gw_helpers, gw_projects):
        monkeypatch.setattr(mod, "request_drive_root", lambda _req, r=root: r)
        monkeypatch.setattr(mod, "request_repo_dir", lambda _req, s=repo_dir: s)

    # 1) Fresh git_url POST where owner saves Location B before record_clone_creation runs -> 409, B stays intact.
    cloned_dir = tmp_path / "cloned_repo"
    cloned_dir.mkdir()
    subprocess.run(["git", "init", str(cloned_dir)], check=True, capture_output=True)
    loc_b = tmp_path / "loc_b"
    loc_b.mkdir()
    subprocess.run(["git", "init", str(loc_b)], check=True, capture_output=True)
    monkeypatch.setattr("ouroboros.project_sources.clone_project_repo", lambda _u, _raw: (str(cloned_dir), "", ""))
    real_clone_obs = fp.record_clone_creation

    def _race_clone(dr, pid, wd, **kw):
        cur = registry.get_project(dr, pid, strict=True)
        pm.update_project_location(dr, pid, working_dir=str(loc_b), expected_location=pm.project_location(cur), system_repo_dir=repo_dir)
        return real_clone_obs(dr, pid, wd, **kw)

    monkeypatch.setattr(fp, "record_clone_creation", _race_clone)
    client = TestClient(Starlette(routes=[
        Route("/api/projects", endpoint=gw_projects.api_projects_list, methods=["GET"]),
        Route("/api/projects", endpoint=gw_projects.api_projects_create, methods=["POST"]),
        Route("/api/projects/from_task", endpoint=gw_projects.api_project_from_task, methods=["POST"]),
        Route("/api/projects/{project_id}", endpoint=gw_projects.api_project_update, methods=["POST"]),
    ]))
    raced = client.post("/api/projects", json={"id": "clone-race", "name": "Clone Race", "git_url": "https://example.invalid/a.git"})
    assert raced.status_code == 409, raced.text
    after = registry.get_project(root, "clone-race", strict=True)
    assert after["working_dir"] == str(loc_b) and after.get("provenance") in (None, "none") and not after.get("clone_url") and "pending_source" not in after

    # 2) Failed with_workspace provisioning -> 503 workspace_provisioning_incomplete (not 200), retry -> 200,
    #    and rename/pin/from_task responses never leak pending_source.
    monkeypatch.setattr("ouroboros.subagent_worktrees.provision_genesis_project",
                        lambda **_k: (_ for _ in ()).throw(RuntimeError("git failed")))
    inc = client.post("/api/projects", json={"id": "gen-fail", "name": "Gen Fail", "with_workspace": True})
    assert inc.status_code == 503 and inc.json()["error_code"] == "workspace_provisioning_incomplete"
    assert inc.json()["project_id"] == "gen-fail" and inc.json()["retryable"] is True
    assert registry.get_project(root, "gen-fail", strict=True)["pending_source"] == {"kind": "with_workspace"}
    renamed = client.post("/api/projects/gen-fail", json={"name": "Gen Renamed", "pinned": True})
    assert renamed.status_code == 200 and "pending_source" not in renamed.json()["project"]
    assert registry.get_project(root, "gen-fail", strict=True)["pending_source"] == {"kind": "with_workspace"}

    gen_dir = tmp_path / "gen_ok"
    gen_dir.mkdir()
    subprocess.run(["git", "init", str(gen_dir)], check=True, capture_output=True)
    monkeypatch.setattr("ouroboros.subagent_worktrees.provision_genesis_project",
                        lambda **_k: type("H", (), {"path": gen_dir, "base_sha": "c" * 40})())
    done = client.post("/api/projects", json={"id": "gen-fail", "name": "Gen Fail", "with_workspace": True})
    assert done.status_code == 200, done.text
    assert done.json()["project"]["provenance"] == "genesis" and done.json()["project"]["working_dir"] == str(gen_dir)
    assert "pending_source" not in registry.get_project(root, "gen-fail", strict=True)

    # 3) Concurrent Location change during with_workspace provisioning propagates 409 (not swallowed).
    monkeypatch.setattr("ouroboros.subagent_worktrees.provision_genesis_project",
                        lambda **kw: (pm.update_project_location(root, "gen-race", working_dir=str(loc_b),
                                      expected_location=pm.project_location(registry.get_project(root, "gen-race", strict=True)),
                                      system_repo_dir=repo_dir),
                                      type("H", (), {"path": gen_dir, "base_sha": "d" * 40})())[1])
    assert client.post("/api/projects", json={"id": "gen-race", "name": "Gen Race", "with_workspace": True}).status_code == 409

    # 4) Concurrent source-less POST losing create_project to a sourced create leaves pending_source intact;
    #    GET /api/projects and already-bound no-name /api/projects/from_task strip pending_source.
    from ouroboros import project_placement as pp
    from ouroboros.task_results import write_task_result

    real_create = registry.create_project
    seeded = {"done": False}

    def _raced_create(dr, pid, **kw):
        if pid == "concurrent-sl" and not seeded["done"]:
            seeded["done"] = True
            real_create(dr, pid, name="Sourced First", origin="owner_ui", pending_source={"kind": "with_workspace"})
        return real_create(dr, pid, **kw)

    monkeypatch.setattr(registry, "create_project", _raced_create)
    sl_resp = client.post("/api/projects", json={"id": "concurrent-sl", "name": "Source-less Second"})
    assert sl_resp.status_code == 200 and "pending_source" not in sl_resp.json()["project"]
    assert registry.get_project(root, "concurrent-sl", strict=True)["pending_source"] == {"kind": "with_workspace"}
    assert all("pending_source" not in row for row in registry.projects_summary(root))

    write_task_result(root, "t-bound", "done", chat_id=1)
    monkeypatch.setattr(gw_projects, "_owner_task_origin", lambda _r, _tid: {"absent": "system"})
    monkeypatch.setattr("ouroboros.project_handoff.enqueue_project_handoff", lambda *_a, **_k: {"status": "ok"})
    first_mv = pp.move_task_to_project(root, "t-bound", "concurrent-sl", name="Sourced First", origin={"absent": "system"},
                                       basis=pp.placement_basis(root, "t-bound", "concurrent-sl"), running={}, pending=[])
    assert first_mv["status"] == "delivered"
    bound_ret = client.post("/api/projects/from_task", json={"task_id": "t-bound", "id": "concurrent-sl"})
    assert bound_ret.status_code == 200 and "pending_source" not in bound_ret.json()["project"]
    assert registry.get_project(root, "concurrent-sl", strict=True)["pending_source"] == {"kind": "with_workspace"}
