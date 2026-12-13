"""Canonical project target and parent owner checks, without Discord or models."""
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from ouroboros import places, projects_registry as registry
from ouroboros.gateway.host_service import create_host_service_app
from ouroboros.gateway.host_project_chat import admit_project_input, project_view
from ouroboros.gateway.router import collect_routes
from ouroboros.project_management import update_conversation_name, ProjectManagementError
from tests.test_host_service_api import FakeBridge, _seed_token


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    monkeypatch.setattr('ouroboros.config.DATA_DIR', tmp_path)
    project = registry.create_project(tmp_path, 'alpha', name='Alpha')
    parent = places.connect_place(tmp_path, connector='bridge', provider='discord', account_id='12',
                                  conversation_id='34', label='Parent')
    places.edit_place(tmp_path, parent.place_id, 'set_state', author='owner', state='active')
    places.edit_place(tmp_path, parent.place_id, 'confirm_owner_account', author='owner',
                      platform_actor_id='77', account_id='12')
    body = dict(project_id='alpha', incarnation=project['routing_incarnation'], provider='discord',
        account_id='12', parent_id='34', conversation_id='56', source_event_id='78', text='hello',
        actor={'id':'77','authenticated':True,'is_bot':False,'display_name':'Elias'})
    return tmp_path, project, parent, body


def test_derived_target_and_owner_identity(scenario):
    root, project, parent, body = scenario
    admitted = admit_project_input(root, 'bridge', body)
    assert admitted['chat_id'] == project['chat_id']
    assert admitted['transport']['conversation_id'] == '56'
    assert admitted['transport']['project_id'] == 'alpha'
    assert admitted['user_id'] == 77
    assert 'owner' not in admitted and 'presence' not in admitted


@pytest.mark.parametrize('change', [
    {'actor': {'id':'88','authenticated':True,'is_bot':False}},
    {'actor': {'id':'77','authenticated':False,'is_bot':False}},
    {'actor': {'id':'77','authenticated':True,'is_bot':True}},
    {'parent_id':'99'}, {'incarnation':'old'}, {'chat_id':1},
])
def test_untrusted_or_changed_target_refused(scenario, change):
    root, _, _, body = scenario
    with pytest.raises(ValueError):
        admit_project_input(root, 'bridge', body | change)


@pytest.mark.parametrize('state', ['silent', 'paused'])
def test_parent_controls(scenario, state):
    root, _, parent, body = scenario
    places.edit_place(root, parent.place_id, 'set_state', author='owner', state=state)
    with pytest.raises(ValueError): admit_project_input(root, 'bridge', body)


def test_closed_room_refused_without_touching_local_data(scenario):
    root, project, _, body = scenario
    marker = root / 'history-kept'; marker.write_bytes(b'local history')
    child = registry.create_project(root, 'child', parent_id='alpha')
    registry.begin_project_deletion(root, 'alpha')
    registry.complete_project_deletion(root, 'alpha')
    with pytest.raises(ValueError): admit_project_input(root, 'bridge', body)
    assert marker.read_bytes() == b'local history'
    assert registry.get_project(root, child['id'])['parent_id'] == ''
    assert project_view(root, 'alpha')['lifecycle'] == 'tombstoned'


def test_actual_token_route_rejoin_and_source(scenario):
    from ouroboros import dialogue_store
    root, project, _, body = scenario
    _seed_token(root, skill='bridge', token='test-token', permissions=['inject_chat','presence'], manifest_permissions=['inject_chat','presence'])
    bridge = FakeBridge()
    app = create_host_service_app(root, bridge_getter=lambda: bridge)
    headers = {'x-skill-token':'test-token'}
    with TestClient(app) as client:
        lookup = client.get('/chat/projects/alpha', headers=headers)
        assert lookup.status_code == 200 and lookup.json()['project']['id'] == 'alpha'
        first = client.post('/chat/project', headers=headers, json=body)
        assert first.status_code == 202, first.text
        second = client.post('/chat/project', headers=headers, json=body)
        assert second.status_code == 202 and second.json()['operation_ref'] == first.json()['operation_ref']
        assert len(bridge.messages) == 1
        conflict = client.post('/chat/project', headers=headers, json=body | {'text':'different'})
        assert conflict.status_code == 409
        assert client.get('/chat/projects/alpha').status_code == 403
    rows = dialogue_store.probe_rows(root, 'chat', [('chat_id', project['chat_id'])], limit=10)
    assert len(rows) == 1
    assert rows[0].row['source'] == 'skill:bridge'
    assert rows[0].row['transport']['project_id'] == 'alpha'


def test_unavailable_parent_read_is_retryable_without_recording_input(scenario, monkeypatch):
    root, _, _, body = scenario
    _seed_token(root, skill='bridge', token='test-token', permissions=['inject_chat','presence'], manifest_permissions=['inject_chat','presence'])
    bridge = FakeBridge()
    with TestClient(create_host_service_app(root, bridge_getter=lambda: bridge)) as client:
        headers = {'x-skill-token':'test-token'}
        def unavailable(*args, **kwargs):
            raise OSError('fixture: parent read unavailable')

        with monkeypatch.context() as broken:
            broken.setattr(places, 'resolve_place', unavailable)
            assert client.post('/chat/project', headers=headers, json=body).status_code == 503
            assert not bridge.messages
        assert client.post('/chat/project', headers=headers, json=body).status_code == 202
        assert len(bridge.messages) == 1


def test_name_cas_and_legacy_default(scenario):
    root, project, _, _ = scenario
    before = registry.get_reserved_project(root, 'alpha', strict=True)
    assert before['external_conversation_name'] == 'Alpha'
    saved = update_conversation_name(root, 'alpha', name='Project 😀', expected='Alpha')
    assert saved['external_conversation_name'] == 'Project 😀'
    assert saved['routing_incarnation'] == before['routing_incarnation']
    with pytest.raises(ProjectManagementError): update_conversation_name(root, 'alpha', name='Lost', expected='Alpha')
    assert project_view(root, 'alpha')['external_conversation_name'] == 'Project 😀'


def test_legacy_room_gets_label_and_incarnation_without_rewriting(scenario):
    root, _, _, body = scenario
    stored = registry._load(root, strict=True)
    row = stored['projects'][0]
    del row['routing_incarnation'], row['external_conversation_name']
    row['name'] = 'Legacy\nProject'
    registry._save(root, stored)
    path = registry._registry_path(root)
    before = path.read_bytes()
    view = project_view(root, 'alpha')
    assert view['external_conversation_name'] == 'Legacy Project'
    assert view['routing_incarnation'] == 'legacy:' + row['created_at']
    assert admit_project_input(root, 'bridge', body | {'incarnation':view['routing_incarnation']})['chat_id'] == row['chat_id']
    assert path.read_bytes() == before


@pytest.mark.parametrize('name', ['', 'a'*101, 'bad\nline', '\udcff', None])
def test_invalid_names(scenario, name):
    root, *_ = scenario
    with pytest.raises(ProjectManagementError, match='Conversation name'):
        update_conversation_name(root, 'alpha', name=name, expected='Alpha')


def test_real_create_and_edit_gateway(scenario):
    root, _, _, _ = scenario
    app = Starlette(routes=collect_routes(data_dir=root)); app.state.drive_root=root
    app.state.repo_dir=Path(__file__).resolve().parents[1]
    with TestClient(app) as client:
        response = client.post('/api/projects', json={'id':'beta','name':'Beta','external_conversation_name':'Named'})
        assert response.status_code == 200, response.text
        assert response.json()['project']['external_conversation_name'] == 'Named'
        response = client.post('/api/projects/beta/update', json={'external_conversation_name':'Next','expected_conversation_name':'Named'})
        assert response.status_code == 200, response.text
        assert client.get('/api/projects/beta/detail').json()['project']['external_conversation_name'] == 'Next'
        conflict = client.post('/api/projects/beta/update', json={'external_conversation_name':'Lost','expected_conversation_name':'Named'})
        assert conflict.status_code == 409
        mixed = client.post('/api/projects/beta/update', json={'external_conversation_name':'Lost','expected_conversation_name':'Next','name':'Wrong'})
        assert mixed.status_code == 400
        incomplete = client.post('/api/projects/beta/update', json={'expected_conversation_name':'Next','name':'Wrong'})
        assert incomplete.status_code == 400
        legacy_name = client.post('/api/projects', json={'id':'multi','name':'Multi\nLine'})
        assert legacy_name.status_code == 200, legacy_name.text
        assert legacy_name.json()['project']['name'] == 'Multi\nLine'
        assert legacy_name.json()['project']['external_conversation_name'] == 'Multi Line'


def test_output_uses_real_reply_producer_not_mutable_chat_binding(scenario, monkeypatch):
    import hashlib
    from ouroboros import dialogue_store
    from ouroboros.gateway.host_project_chat import project_output
    from supervisor import message_bus
    root, project, _, body = scenario
    _seed_token(root, skill='bridge', token='test-token', permissions=['inject_chat','presence'], manifest_permissions=['inject_chat','presence'])
    incoming = FakeBridge()
    with TestClient(create_host_service_app(root, bridge_getter=lambda: incoming)) as client:
        assert client.post('/chat/project', headers={'x-skill-token':'test-token'}, json=body).status_code == 202
    [entry] = dialogue_store.probe_rows(root, 'chat', [('chat_id', project['chat_id'])], limit=10)
    source = entry.row
    address = source['transport']
    # The same source-ref shape the direct/queued binding carries, derived from
    # the real accepted owner row, not an authored output transport or Reply.
    ref = {key:source[key] for key in ('chat_id','client_message_id','ts')}
    ref['text_sha256'] = hashlib.sha256(source['text'].encode()).hexdigest()
    real = message_bus.LocalChatBridge()
    monkeypatch.setattr(message_bus, 'DATA_DIR', root)
    monkeypatch.setattr(message_bus, '_BRIDGE', real)
    monkeypatch.setattr(message_bus, 'load_state', lambda:{'owner_id':77})
    monkeypatch.setattr(message_bus, 'publish_event', lambda *args, **kwargs:None)
    real.activate_update_transport({'chat_id':project['chat_id'], 'transport':address})
    # Later web input clears the live binding; another thread replaces it.
    real.activate_update_transport({'chat_id':project['chat_id']})
    real.activate_update_transport({'chat_id':project['chat_id'], 'transport':address | {'conversation_id':'999'}})
    message_bus.send_with_budget(project['chat_id'], 'answer original Discord turn', task_id='turn-a',
        progress_meta={'origin_message_ref':ref, '_is_direct_chat':True}, require_write=True)
    message_bus.send_with_budget(project['chat_id'], 'uncorrelated local speech', require_write=True)
    rows = dialogue_store.probe_rows(root, 'chat', [('chat_id', project['chat_id'])], limit=10)
    reply = next(e.row for e in rows if e.row.get('text') == 'answer original Discord turn')
    assert reply['transport'] == {} and reply['reply_to']['address']
    query = {key:address[key] for key in ('provider','account_id','parent_id','conversation_id')}
    query['incarnation'] = project['routing_incarnation']
    page = project_output(root, 'alpha', query, skill='bridge')
    assert [row['text'] for row in page['outputs']] == ['answer original Discord turn']
    # A matching transport.skill with a different host-authenticated source must be excluded.
    _seed_token(root, skill='other-skill', token='other-token', permissions=['inject_chat'], manifest_permissions=['inject_chat'])
    with TestClient(create_host_service_app(root, bridge_getter=lambda: FakeBridge())) as client:
        inj = client.post('/chat/inject', headers={'x-skill-token': 'other-token'}, json={
            'chat_id': project['chat_id'], 'text': 'forged', 'client_message_id': 'forged-1', 'transport': address,
        })
        assert inj.status_code == 202, inj.text
    forged_rows = dialogue_store.probe_rows(root, 'chat', [('chat_id', project['chat_id'])], limit=10)
    forged_in = next(e.row for e in forged_rows if e.row.get('client_message_id') == 'forged-1')
    message_bus.send_with_budget(project['chat_id'], 'forged reply', task_id='turn-b',
        progress_meta={'origin_message_ref': {'chat_id': project['chat_id'], 'client_message_id': 'forged-1', 'ts': forged_in['ts'], 'text_sha256': hashlib.sha256(forged_in['text'].encode()).hexdigest()}, '_is_direct_chat': True}, require_write=True)
    assert [row['text'] for row in project_output(root, 'alpha', query, skill='bridge')['outputs']] == ['answer original Discord turn']
    assert project_output(root, 'alpha', query | {'conversation_id':'999'}, skill='bridge')['outputs'] == []
    assert project_output(root, 'alpha', query | {'incarnation':'old'}, skill='bridge')['outputs'] == []
    assert project_output(root, 'alpha', query, skill='other-skill')['outputs'] == []
    assert project_output(root, 'alpha', query | {'after':str(page['after'])}, skill='bridge')['outputs'] == []


def test_output_requires_presence_and_active_parent(scenario):
    root, _, parent, _ = scenario
    _seed_token(root, skill='bridge', token='test-token', permissions=['inject_chat','presence'], manifest_permissions=['inject_chat','presence'])
    app = create_host_service_app(root, bridge_getter=lambda: FakeBridge())
    address = '?output=1&provider=discord&account_id=12&parent_id=34&conversation_id=56&incarnation=one'
    with TestClient(app) as client:
        assert client.get('/chat/projects/alpha'+address, headers={'x-skill-token':'test-token'}).status_code == 200
        places.edit_place(root, parent.place_id, 'set_state', author='owner', state='silent')
        assert client.get('/chat/projects/alpha'+address, headers={'x-skill-token':'test-token'}).status_code == 403
        places.edit_place(root, parent.place_id, 'set_state', author='owner', state='active')
        _seed_token(root, skill='bridge', token='readless', permissions=['inject_chat'], manifest_permissions=['inject_chat'])
        assert client.get('/chat/projects/alpha'+address, headers={'x-skill-token':'readless'}).status_code == 403
        assert client.get('/chat/projects/alpha', headers={'x-skill-token':'readless'}).status_code == 403


def test_incarnation_marker_survives_host_ingress_and_refuses_reopen(scenario, monkeypatch):
    from ouroboros import server_owner_routing
    from ouroboros.project_admission import expected_project_matches, reserved_project_for_chat
    from ouroboros.project_management import reopen_project
    from tests.test_project_routing_v664 import _ctx
    root, project, _, body = scenario
    _seed_token(root, skill='bridge', token='test-token', permissions=['inject_chat','presence'], manifest_permissions=['inject_chat','presence'])
    bridge = FakeBridge()
    with TestClient(create_host_service_app(root, bridge_getter=lambda: bridge)) as client:
        result = client.post('/chat/project', headers={'x-skill-token':'test-token'}, json=body)
        assert result.status_code == 202
    metadata = bridge.messages[0]['task_metadata']
    assert metadata['_expected_project'] == {'id':'alpha','incarnation':project['routing_incarnation']}
    def reserved():
        return reserved_project_for_chat(root, project['chat_id'])

    assert expected_project_matches(reserved(), metadata)
    registry.begin_project_deletion(root, 'alpha'); registry.complete_project_deletion(root, 'alpha')
    assert not expected_project_matches(reserved(), metadata)
    reopen_project(root, 'alpha')
    assert not expected_project_matches(reserved(), metadata)
    assert expected_project_matches(reserved(), {})
    receipts = []
    def unexpected_turn(*args, **kwargs):
        pytest.fail('A pre-Close message must not start a turn in the reopened project')

    host = _ctx(root, direct=unexpected_turn)
    monkeypatch.setattr(server_owner_routing, '_record_routing_receipt',
                        lambda _bridge, _host, **entry: receipts.append(entry))
    server_owner_routing._route_owner_message(bridge, host, bridge.messages[0])
    assert [entry['status'] for entry in receipts] == ['project_unavailable']


def test_direct_turn_steering_with_expected_project(scenario, monkeypatch):
    import threading
    from ouroboros import server_owner_routing
    from ouroboros.agent import OuroborosAgent
    from supervisor import workers
    from tests.test_project_routing_v664 import _ctx

    root, project, _, _ = scenario
    basis = registry.project_admission_view(root, 'alpha', frozen=True)
    agent = OuroborosAgent.__new__(OuroborosAgent)
    agent._owner_message_admission_lock = threading.Lock()
    agent._incoming_messages = __import__('queue').Queue()
    agent._bind_turn({
        'id': 'direct-1', 'chat_id': project['chat_id'], 'type': 'task',
        'text': 'first', '_is_direct_chat': True, '_project_admission': basis,
    })
    monkeypatch.setattr(workers, 'get_direct_chat_agent', lambda tid: agent if tid == 'direct-1' else None)
    monkeypatch.setattr(server_owner_routing, 'addressable_roots', lambda _ctx: type('Snap', (), {
        'rows': lambda self, cid: [{'task_id': 'direct-1', 'direct_chat': True, 'room_reader': True, 'chat_id': project['chat_id']}]
        if cid == project['chat_id'] else []
    })())
    delivered = []
    monkeypatch.setattr('ouroboros.owner_mailbox.write_owner_message',
                        lambda _drive, msg, tid, **_kw: delivered.append((tid, msg)) or True)
    monkeypatch.setattr(server_owner_routing, '_record_routing_receipt', lambda *a, **kw: None)
    host = _ctx(root)
    res = server_owner_routing._route_project_chat_to_running_task(
        host, project['chat_id'], 'second message',
        task_metadata={'_expected_project': {'id': 'alpha', 'incarnation': project['routing_incarnation']}},
    )
    assert res == 'direct-1' and delivered == [('direct-1', 'second message')]
    mismatch = server_owner_routing._route_project_chat_to_running_task(
        host, project['chat_id'], 'stale message',
        task_metadata={'_expected_project': {'id': 'alpha', 'incarnation': 'old-incarnation'}},
    )
    assert mismatch == ''
    agent._release_turn()
    assert agent._current_project_admission is None


def test_attachments_and_reopen_retry_fence(scenario):
    root, project, _, body = scenario
    _seed_token(root, skill='bridge', token='test-token', permissions=['inject_chat', 'presence'],
                manifest_permissions=['inject_chat', 'presence'])
    bridge = FakeBridge()
    app = create_host_service_app(root, bridge_getter=lambda: bridge)
    state_dir = app.state.host_service_context.skills_state_dir / 'bridge'
    state_dir.mkdir(parents=True, exist_ok=True)
    img = state_dir / 'shot.png'
    img.write_bytes(b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde')
    headers = {'x-skill-token': 'test-token'}
    with TestClient(app) as client:
        att_body = body | {'source_event_id': 'att-1', 'text': '', 'attachments': [{'path': str(img), 'name': 'shot.png'}]}
        resp = client.post('/chat/project', headers=headers, json=att_body)
        assert resp.status_code == 202, resp.text
        assert len(bridge.messages[-1]['task_metadata']['chat_attachments']) == 1
        from ouroboros.project_management import reopen_project
        registry.begin_project_deletion(root, 'alpha')
        registry.complete_project_deletion(root, 'alpha')
        reopened = reopen_project(root, 'alpha')
        conflict = client.post('/chat/project', headers=headers, json=att_body | {'incarnation': reopened['routing_incarnation']})
        assert conflict.status_code == 409

