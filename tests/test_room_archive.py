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
