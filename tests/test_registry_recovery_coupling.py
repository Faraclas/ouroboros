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
