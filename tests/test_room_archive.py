"""Archive transport, paging and live partition tests on disposable data only."""

import asyncio
import json
import sys
from types import ModuleType, SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from ouroboros import dialogue_store as ds, projects_registry
from ouroboros.gateway import history, ws
from ouroboros.gateway.chat_archive import make_chat_archive_endpoint
from ouroboros.room_archive import _PAGE_ROWS
from tests import _dialogue


PROJECT = 420513
ORPHAN = 420514
HOSTILE_TEXT = '<button autofocus>not an archive control</button>\nhttps://example.test/not-a-link'


def archive_app(root):
    return Starlette(routes=[
        Route('/api/chat/archive', make_chat_archive_endpoint(root)),
        Route('/api/chat/history', history.make_chat_history_endpoint(root)),
    ])


def unavailable_registry(root):
    path = root / 'state' / 'projects.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{incomplete', encoding='utf-8')


@pytest.fixture
def archive_profile(tmp_path, monkeypatch):
    # This file tests the transport against its evidence-provider contract;
    # the sibling evidence unit suite separately tests its real selector.
    module = ModuleType('ouroboros.room_archive_evidence')
    rooms = [{'room': str(PROJECT), 'chat_id': PROJECT, 'name': 'Saved room one'}]

    def evidence(root, conn, staged=None):
        assert root == tmp_path
        assert staged == "staged"
        assert conn.execute("SELECT next_seq FROM streams WHERE stream='chat'").fetchone()

        def place(room, row):
            if row.get('chat_id') == room['chat_id'] and not row.get('private'):
                return {'text': row['text'], 'ts': row.get('ts', ''), 'role': 'user'}

        place.fingerprint = repr(rooms)
        return rooms, [], place

    module.archive_evidence = evidence
    module.stage_files = lambda root: "staged"
    module.files_unchanged = lambda root, staged: staged == "staged"
    monkeypatch.setitem(sys.modules, module.__name__, module)
    unavailable_registry(tmp_path)
    for chat_id, text in [*((1, f'Main {i}') for i in range(_PAGE_ROWS + 2)),
                          (PROJECT, HOSTILE_TEXT), (ORPHAN, 'orphan must not appear')]:
        ds.append(tmp_path, 'chat', {'chat_id': chat_id, 'direction': 'in', 'text': text})
    ds.append(tmp_path, 'chat', {'chat_id': PROJECT, 'direction': 'in', 'text': 'private must not appear', 'private': True})
    return tmp_path, rooms


def test_missing_store_does_not_import_or_materialize(tmp_path):
    unavailable_registry(tmp_path)
    _dialogue.seed(tmp_path, live={'chat': [{'chat_id': 1, 'direction': 'in', 'text': 'unimported'}]})
    before = {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}
    with TestClient(archive_app(tmp_path)) as client:
        response = client.get('/api/chat/archive')
    assert response.status_code == 503
    assert response.json()['reason_code'] == 'archive_source_unavailable'
    assert not ds.path(tmp_path).exists()
    assert before == {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}


def test_healthy_registry_never_offers_archive_or_creates_store(tmp_path):
    with TestClient(archive_app(tmp_path)) as client:
        response = client.get('/api/chat/archive')
    assert response.status_code == 200 and response.json() == {'state': 'not_needed'}
    assert not ds.path(tmp_path).exists()


def test_project_is_a_separate_bounded_archive_selection(archive_profile):
    root, rooms = archive_profile
    before = _dialogue.chat_rows(root)
    with TestClient(archive_app(root)) as client:
        for chat_id in (1, PROJECT, ORPHAN):
            failed = client.get('/api/chat/history', params={'chat_id': chat_id})
            assert failed.status_code == 503
            assert failed.json()['reason_code'] == 'project_registry_unavailable'
            assert failed.json()['messages'] == []
        main = client.get('/api/chat/archive').json()
        assert main['state'] == 'available' and main['complete'] is False
        assert [room['room'] for room in main['rooms']] == ['main', str(PROJECT)]
        assert main['room'] == 'main' and main['has_more']
        assert [row['text'] for row in main['messages']] == [f'Main {i}' for i in range(2, _PAGE_ROWS + 2)]
        cursor = main['next_cursor']
        older = client.get('/api/chat/archive', params={'before': cursor}).json()
        assert [row['text'] for row in older['messages']] == ['Main 0', 'Main 1']
        assert older['next_cursor'] is None and not older['has_more']
        project = client.get('/api/chat/archive', params={'room': PROJECT}).json()
        assert [row['text'] for row in project['messages']] == [HOSTILE_TEXT]
        assert 'rows_omitted' in project['limits']
        assert client.get('/api/chat/archive', params={'room': PROJECT, 'before': cursor}).status_code == 409
        assert client.get('/api/chat/archive', params={'room': ORPHAN}).status_code == 404
        assert client.get('/api/chat/archive', params={'before': 'not-an-archive-cursor'}).status_code == 400
        assert client.get('/api/chat/archive?room=main&room=main').status_code == 400
        assert client.post('/api/chat/archive').status_code == 405
        rooms[0]['name'] = 'Different placement evidence'
        assert client.get('/api/chat/archive', params={'before': cursor}).status_code == 409
        rooms.clear()
        assert client.get('/api/chat/archive', params={'room': PROJECT, 'before': cursor}).status_code == 409
    assert before == _dialogue.chat_rows(root)


def test_archive_retries_at_pending_import_frontier(archive_profile):
    root, _ = archive_profile
    with ds.transaction(root, write=True) as conn:
        [frontier] = conn.execute(
            "SELECT seq FROM dialogue WHERE stream='chat' AND chat_id=1 ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        conn.execute("INSERT INTO import_ledger (stream,name,base,size,state) VALUES ('chat','fixture',0,?,'pending')",
                     (frontier,))
    with TestClient(archive_app(root)) as client:
        response = client.get('/api/chat/archive')
        assert response.headers['cache-control'] == 'no-store'
        page = response.json()
        assert [row['text'] for row in page['messages']] == [f'Main {_PAGE_ROWS + 1}']
        assert 'importing' in page['limits'] and page['has_more']
        before = page['next_cursor']
        pending = client.get('/api/chat/archive', params={'before': before})
        assert pending.status_code == 503 and pending.json()['reason_code'] == 'migrating'
        with ds.transaction(root, write=True) as conn:
            conn.execute("UPDATE import_ledger SET state='imported' WHERE name='fixture'")
        older = client.get('/api/chat/archive', params={'before': before}).json()
        assert older['messages'][-1]['text'] == f'Main {_PAGE_ROWS}'


def test_actual_socket_fanout_withholds_unclassified_room_but_keeps_main_and_control(monkeypatch):
    async def verify():
        frames = []

        async def send_text(text):
            frames.append(json.loads(text))

        monkeypatch.setattr(ws, '_ws_clients', [SimpleNamespace(send_text=send_text)])
        ids = None
        monkeypatch.setattr(projects_registry, 'project_thread_partition', lambda _root: ids, raising=False)
        project_photo = {'type': 'photo', 'chat_id': PROJECT, 'caption': 'public only if classifiable'}
        project_log = {'type': 'log', 'chat_id': 1, 'data': {'chat_id': PROJECT}}
        main = {'type': 'chat', 'chat_id': 1, 'content': 'deliberately Main'}
        old_main_log = {'type': 'log', 'chat_id': 0, 'data': {'message': 'legacy Main'}}
        undecided_task_log = {'type': 'log', 'chat_id': 0, 'data': {'task_id': 'no address'}}
        control = {'type': 'heartbeat'}
        for frame in (project_photo, project_log, {'type': 'typing', 'chat_id': ORPHAN},
                      {'type': 'quiz_state', 'chat_id': PROJECT}, {'type': 'card_state', 'chat_id': PROJECT},
                      undecided_task_log, main, old_main_log, control):
            await ws.broadcast_ws(frame)
        assert frames == [main, old_main_log, control]
        ids = frozenset({PROJECT})
        await ws.broadcast_ws(project_photo)
        await ws.broadcast_ws(project_log)
        await ws.broadcast_ws({'type': 'chat', 'chat_id': ORPHAN, 'content': 'External transport'})
        assert frames[3:5] == [{**project_photo, 'project_thread': True}, {**project_log, 'project_thread': True}]
        assert 'project_thread' not in frames[5]
        assert 'project_thread' not in project_photo  # fanout never rewrites the source event

    asyncio.run(verify())


def _outage_fanout(monkeypatch, bound_chat, frames_in, partition=lambda _root: None):
    """Frames that reach a live socket through the real fanout while the partition is `partition`."""
    from supervisor import state

    monkeypatch.setattr(state, 'load_state', lambda: {'owner_external_chat_id': bound_chat})
    monkeypatch.setattr(projects_registry, 'project_thread_partition', partition, raising=False)
    out = []

    async def send_text(text):
        out.append(json.loads(text))

    monkeypatch.setattr(ws, '_ws_clients', [SimpleNamespace(send_text=send_text)])

    async def run():
        for frame in frames_in:
            await ws.broadcast_ws(frame)

    asyncio.run(run())
    return out


def test_registry_outage_delivers_owner_bound_external_main_and_withholds_unbound(monkeypatch):
    bound = {'type': 'chat', 'chat_id': ORPHAN, 'content': 'owner on the external transport'}
    typing = {'type': 'typing', 'chat_id': ORPHAN}
    log_frame = {'type': 'log', 'chat_id': 1, 'data': {'chat_id': ORPHAN, 'message': 'x'}}
    unbound = {'type': 'chat', 'chat_id': PROJECT, 'content': 'could be a Project room'}
    addressless = {'type': 'log', 'chat_id': 0, 'data': {'task_id': 't'}}
    frames = [bound, typing, log_frame, unbound, addressless]
    out = _outage_fanout(monkeypatch, ORPHAN, frames)
    assert out == [bound, typing, log_frame]  # proven Main, never stamped as a Project thread
    assert _outage_fanout(monkeypatch, None, frames) == []  # no binding proves nothing
    assert _outage_fanout(monkeypatch, 'not-int', frames) == []
    # A healthy partition stays authoritative and spends no state read on Project frames.
    assert _outage_fanout(monkeypatch, ORPHAN, [unbound], lambda _r: frozenset({PROJECT})) == [
        {**unbound, 'project_thread': True}]


def test_unresolved_partition_io_does_not_block_the_event_loop(tmp_path, monkeypatch):
    import threading

    # Main-only profile: no primary, so cold AND repeated fanout must consult the
    # dialogue store. Observe entry to the real transaction; don't simulate a slow disk.
    ds.append(tmp_path, 'chat', {'chat_id': 1, 'source': 'web', 'direction': 'in', 'text': 'Main'})
    monkeypatch.setattr(ws, 'DATA_DIR', tmp_path)
    real_transaction = ds.transaction
    delivered = []

    async def send_text(text):
        delivered.append(json.loads(text))

    monkeypatch.setattr(ws, '_ws_clients', [SimpleNamespace(send_text=send_text)])

    async def verify():
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        entered = asyncio.Event()
        read_threads = []

        def observe_read(*args, **kwargs):
            if not kwargs['write']:
                read_threads.append(threading.get_ident())
                loop.call_soon_threadsafe(entered.set)
            return real_transaction(*args, **kwargs)

        monkeypatch.setattr(ds, 'transaction', observe_read)
        for attempt in range(2):
            entered.clear()
            frame = {'type': 'chat', 'chat_id': ORPHAN, 'content': str(attempt)}
            with real_transaction(tmp_path, write=True) as writer:
                writer.execute("UPDATE meta SET value=value WHERE key='cutover'")
                pending = asyncio.create_task(ws.broadcast_ws(frame))
                await asyncio.wait_for(entered.wait(), 5)
                # The loop must still serve a heartbeat before releasing the writer.
                # WAL readers may finish before or after the heartbeat. What
                # matters is delivery inside the open writer, not send order.
                heartbeat = {'type': 'heartbeat', 'sequence': attempt}
                await ws.broadcast_ws(heartbeat)
                assert heartbeat in delivered
            await asyncio.wait_for(pending, 5)
            assert frame in delivered
        assert read_threads and loop_thread not in read_threads

    asyncio.run(verify())


def test_message_bus_to_ws_avoids_duplicate_partition_and_ignores_spoofed_stamp(tmp_path, monkeypatch):
    from supervisor import message_bus
    from tests.test_message_bus import _make_bridge

    project = projects_registry.create_project(tmp_path, 'pine', name='Pine')
    project_chat = int(project['chat_id'])
    monkeypatch.setattr(message_bus, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(ws, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(message_bus, 'log_chat', lambda *a, **k: {'row_id': 1})

    calls = []
    real_partition = projects_registry.project_thread_partition

    def counted_partition(drive_root):
        calls.append(drive_root)
        return real_partition(drive_root)

    monkeypatch.setattr(projects_registry, 'project_thread_partition', counted_partition)

    bridge = _make_bridge(monkeypatch)
    bridge._broadcast_fn = ws.broadcast_ws_sync

    # 1) With no WS clients connected, message_bus -> broadcast_ws_sync performs zero partition checks.
    async def check_no_clients():
        ws._event_loop = asyncio.get_running_loop()
        ws._ws_clients = []
        bridge.send_message(project_chat, 'quiet room', task_id='t-1', is_progress=True)
        bridge.send_message(1, 'quiet main', task_id='t-2', is_progress=True)
        await asyncio.sleep(0.05)

    try:
        asyncio.run(check_no_clients())
    finally:
        ws._event_loop = None
    assert calls == []

    # 2) With a connected WS client, Main uses zero partition checks and a Project message uses exactly one.
    delivered = []

    async def send_text(text):
        delivered.append(json.loads(text))

    async def check_with_client():
        ws._event_loop = asyncio.get_running_loop()
        ws._ws_clients = [SimpleNamespace(send_text=send_text)]
        bridge.send_message(1, 'main', task_id='t-main', is_progress=True)
        bridge.send_message(project_chat, 'room', task_id='t-proj', is_progress=True)
        await asyncio.sleep(0.05)

    try:
        asyncio.run(check_with_client())
    finally:
        ws._event_loop = None
        ws._ws_clients = []
    assert len(calls) == 1
    assert [f.get('project_thread') for f in delivered] == [None, True]

    # 3) Spoofed project_thread on a Main/unregistered frame is stripped at WS fan-out, and
    # card_delivery / task_decision / message_ingress all share the WS-sink skip (1 call per Project frame).
    from ouroboros.gateway import task_decision
    from supervisor import card_delivery

    delivered.clear()
    calls.clear()
    monkeypatch.setattr(task_decision, 'log_chat', lambda *a, **k: None, raising=False)
    monkeypatch.setattr(card_delivery, 'publish_event', lambda *a, **k: None)
    monkeypatch.setattr(card_delivery, 'record_publication', lambda *a, **k: None)
    monkeypatch.setattr(message_bus, 'accept_local_message', lambda _b, _r, text, **kw: ({
        'text': text, 'ts': '2026-12-16T00:00:00Z', 'ingress_accepted': True,
    }, False))
    monkeypatch.setattr(message_bus, 'get_bridge', lambda: bridge)
    monkeypatch.setattr(bridge, 'enqueue_local_message', lambda *a, **k: None)
    monkeypatch.setattr('supervisor.message_ingress.hand_over', lambda *a, **k: None)
    monkeypatch.setattr('ouroboros.dialogue_store.complete_dispatch', lambda *a, **k: None)

    async def check_all_producers():
        ws._event_loop = asyncio.get_running_loop()
        ws._ws_clients = [SimpleNamespace(send_text=send_text)]
        ws.broadcast_ws_sync({'type': 'chat', 'chat_id': 1, 'content': 'spoof', 'project_thread': True})
        card_delivery.send_card(bridge, {'card_id': 'c1', 'kind': 'notice', 'title': 'T', 'fallback_text': 'hi'},
                                project_chat, task_id='t-card', interactive=False)
        task_decision.deliver_as_owner_message(tmp_path, project_chat, 'decision reply', 'td-1')
        bridge.handle_web_message('owner echo', client_message_id='web-1', chat_id=project_chat, project_id='pine')
        await asyncio.sleep(0.05)

    try:
        asyncio.run(check_all_producers())
    finally:
        ws._event_loop = None
        ws._ws_clients = []
    assert len(calls) == 3  # 0 for spoofed chat 1 + 1 each for card, task_decision, message_ingress
    assert [f.get('project_thread') for f in delivered] == [None, True, True, True]

    # 4) send_quiz skips registry lookup for Main and lets WS classify the quiz + pointer frames cleanly.
    delivered.clear()
    calls.clear()
    monkeypatch.setattr(message_bus, 'publish_event', lambda *a, **k: None)
    monkeypatch.setattr('supervisor.log_addressing.resolve_quiz_publication', lambda _dr, _tid, _prior, cid: cid)
    monkeypatch.setattr('ouroboros.owner_quiz.record_publication', lambda _dr, _tid, _qid, cid: {
        'publication_chat_id': cid, 'question': 'Q?', 'options': ['A', 'B'],
        'stake': '', 'assumption': 'A', 'state': 'open',
    })
    monkeypatch.setattr('ouroboros.owner_quiz.quiz_states', lambda *_a, **_k: {})

    async def check_quiz_producers():
        ws._event_loop = asyncio.get_running_loop()
        ws._ws_clients = [SimpleNamespace(send_text=send_text)]
        assert bridge.send_quiz(1, quiz_id='qz-main', question='Q?', options=[{'label': 'A'}, {'label': 'B'}],
                                assumption='A', task_id='t-qz1')[0]
        assert bridge.send_quiz(project_chat, quiz_id='qz-proj', question='Q?', options=[{'label': 'A'}, {'label': 'B'}],
                                assumption='A', task_id='t-qz2')[0]
        await asyncio.sleep(0.05)

    try:
        asyncio.run(check_quiz_producers())
    finally:
        ws._event_loop = None
        ws._ws_clients = []
    assert [f.get('project_thread') for f in sorted(delivered, key=lambda x: (str(x.get('type') or ''), str(x.get('quiz_id') or '')))] == [None, None, True]
    assert len(calls) == 1  # Main quiz: 0; Project quiz: 1 WS partition check (plus 1 single project lookup for name)

    # 5) Warm lens + new room creation on the same root: B's first frame carries project_thread=True.
    from ouroboros import project_registry_recovery as prr

    delivered.clear()
    calls.clear()
    cedar = projects_registry.create_project(tmp_path, 'cedar', name='Cedar')
    cedar_chat = int(cedar['chat_id'])
    read_calls = []
    orig_read_primary = prr.read_primary

    async def check_warm_create():
        ws._event_loop = asyncio.get_running_loop()
        ws._ws_clients = [SimpleNamespace(send_text=send_text)]
        bridge.send_message(cedar_chat, 'cedar first', task_id='t-cedar', is_progress=True)
        await asyncio.sleep(0.05)

    try:
        with monkeypatch.context() as m:
            m.setattr(prr, 'read_primary', lambda *a, **kw: (read_calls.append(1), orig_read_primary(*a, **kw))[1])
            asyncio.run(check_warm_create())
    finally:
        ws._event_loop = None
        ws._ws_clients = []
    assert len(calls) == 1
    assert read_calls == []
    assert [f.get('project_thread') for f in delivered] == [True]

    # 6) Concurrent Reset removing .seal during _publish drops warm lens and withholds project_thread on WS fan-out.
    from supervisor.state_initialization import mark_pending

    mark_pending(tmp_path, origin='boot')
    delivered.clear()
    calls.clear()
    orig_publish = prr._publish

    def publish_then_unlink_seal(root, **kwargs):
        res = orig_publish(root, **kwargs)
        prr.seal_path(root).unlink()
        return res

    monkeypatch.setattr(prr, '_publish', publish_then_unlink_seal)
    birch = projects_registry.create_project(tmp_path, 'birch', name='Birch')
    birch_chat = int(birch['chat_id'])

    async def check_withheld_after_seal_loss():
        ws._event_loop = asyncio.get_running_loop()
        ws._ws_clients = [SimpleNamespace(send_text=send_text)]
        bridge.send_message(birch_chat, 'birch withheld', task_id='t-birch', is_progress=True)
        await asyncio.sleep(0.05)

    try:
        asyncio.run(check_withheld_after_seal_loss())
    finally:
        ws._event_loop = None
        ws._ws_clients = []
    assert len(calls) == 1
    assert delivered == []
