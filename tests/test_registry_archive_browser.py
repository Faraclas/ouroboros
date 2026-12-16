"""Main's recovery offer opens an inert historical reader, not a live room."""
import json
from urllib.parse import urlsplit

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from ouroboros import dialogue_store as ds, projects_registry as registry, room_archive_evidence as evidence
from ouroboros.gateway.router import collect_routes
from ouroboros.test_evidence import diagnostic_directory
from tests.test_subscription_setup_browser import subscription_ui  # noqa: F401

pytestmark = pytest.mark.ui_browser

_VIEWPORTS = [
    (1440, 900, 'dark'),
    (1440, 900, 'light'),
    (390, 844, 'dark'),
    (390, 844, 'light'),
]


def _make_server(root):
    app = Starlette(routes=collect_routes(data_dir=root))
    app.state.drive_root = root
    return app


def _assert_no_horizontal_overflow(page, modal):
    metrics = modal.evaluate("""dialog => {
        const body = dialog.querySelector('.document-reader-body');
        const select = dialog.querySelector('select.ui-control');
        const doc = dialog.ownerDocument.documentElement;
        return {
            docOverflow: doc.scrollWidth - doc.clientWidth,
            bodyOverflow: body ? body.scrollWidth - body.clientWidth : 0,
            selectOverflow: select ? select.scrollWidth - select.clientWidth : 0,
        };
    }""")
    assert metrics['docOverflow'] <= 0, metrics
    assert metrics['bodyOverflow'] <= 0, metrics


def test_archive_offer_room_selection_and_return(subscription_ui, tmp_path):
    from playwright.sync_api import expect

    root = tmp_path / 'profile'
    room = registry.create_project(root, 'orchard', name='Orchard notes')
    long_room = registry.create_project(
        root,
        'long-orchard',
        name='Very long historical orchard harvest planning room name for overflow check',
    )
    registry.bind_task_to_project(root, 'pear-task', room['id'], origin={'absent': 'system'})
    registry.bind_task_to_project(root, 'cider-task', long_room['id'], origin={'absent': 'system'})
    for chat_id, text, extra in [
        (1, 'Main notebook entry.', {}),
        (room['chat_id'], 'The pears are ripe.', {'project_id': room['id'], 'task_id': 'pear-task'}),
        (long_room['chat_id'], 'Cider press checklist.', {'project_id': long_room['id']}),
    ]:
        ds.append(root, 'chat', dict(chat_id=chat_id, text=text, ts='2026-06-12T09:30:00Z',
                                     source='web', direction='in', client_message_id=f'msg-{chat_id}', **extra))
    registry._registry_path(root).unlink()
    # The certified copy is gone too. Binding + stored words survive, not routing authority.
    registry._registry_witness_path(root).unlink()
    registry.reconcile_projects(root)
    # Full SPA; only unrelated settings/worker chrome is fixture data. The history and archive
    # requests take the actual registered routes and read the same disposable SQL/profile files.
    ui = subscription_ui
    out = diagnostic_directory(tmp_path, 'registry-archive')
    with TestClient(_make_server(root)) as client:
        def serve(route):
            url = urlsplit(route.request.url)
            assert route.request.method == 'GET'
            res = client.get(url.path + ('?' + url.query if url.query else ''))
            route.fulfill(status=res.status_code, body=res.content, content_type='application/json')

        for width, height, theme in _VIEWPORTS:
            page = ui['new_page'](viewport={'width': width, 'height': height}, color_scheme=theme)
            page.add_init_script(f"localStorage.setItem('ouroboros.theme','{theme}')")
            page.route('**/api/chat/history*', serve)
            page.route('**/api/chat/archive*', serve)
            page.goto(ui['url'], wait_until='domcontentloaded')
            button = page.get_by_role('button', name='Open read-only archive')
            button.click()
            modal = page.get_by_role('dialog', name='Incomplete chat archive')
            expect(modal).to_contain_text('Main notebook entry.')
            expect(modal).not_to_contain_text('The pears are ripe.')
            select = modal.get_by_role('combobox', name='Saved room')
            expect(select).to_have_class('ui-control')
            select.select_option(str(long_room['chat_id']))
            expect(modal).to_contain_text('Cider press checklist.')
            _assert_no_horizontal_overflow(page, modal)
            select.select_option(str(room['chat_id']))
            expect(modal).to_contain_text('The pears are ripe.')
            expect(modal).not_to_contain_text('Main notebook entry.')
            expect(modal.locator('textarea, input, [contenteditable=true], a[href]')).to_have_count(0)
            _assert_no_horizontal_overflow(page, modal)
            page.screenshot(path=str(out / f'{width}-{theme}.png'), animations='disabled')
            page.keyboard.press('Escape')
            expect(modal).to_have_count(0)
            expect(button).to_be_focused()
            expect(page.locator('#chat-messages')).not_to_contain_text('The pears are ripe.')
            page.close()
    assert not registry._registry_path(root).exists()


def test_archive_discloses_room_selection_limits(subscription_ui, tmp_path, monkeypatch):
    from playwright.sync_api import expect

    ui = subscription_ui
    out = diagnostic_directory(tmp_path, 'registry-archive-limits')

    # Case 1: Truncated notice window withholds a non-derived room -> rooms_withheld_unverified
    withheld_root = tmp_path / 'withheld'
    (withheld_root / 'state').mkdir(parents=True, exist_ok=True)
    (withheld_root / 'state' / 'projects.json.committed').write_bytes(b'')
    legacy_chat = registry.project_chat_id('legacy') + 1
    uno_chat = registry.project_chat_id('uno')
    host = {'direction': 'out', 'role': 'system', 'ts': '2026-06-12T09:30:00Z', 'chat_id': 1}
    ds.append(withheld_root, 'chat', {'direction': 'in', 'ts': '2026-06-12T09:29:00Z', 'chat_id': 1,
                                      'text': 'Main recovery log.'})
    ds.append(withheld_root, 'chat', {'direction': 'in', 'ts': '2026-06-12T09:31:00Z', 'chat_id': uno_chat,
                                      'text': 'Uno saved note.'})
    ds.append(withheld_root, 'chat', {**host, 'type': 'project_started', 'project_id': 'legacy',
                                      'project_name': 'Legacy room', 'text': 'Legacy room'})
    for name in ('uno', 'dos', 'tres'):
        ds.append(withheld_root, 'chat', {**host, 'type': 'project_started', 'project_id': name,
                                          'project_name': f'Room {name}', 'text': name})
    (withheld_root / 'state' / 'project_task_bindings.json').write_text(json.dumps({
        '_schema_version': 1,
        'bindings': {
            'legacy-task': {
                'task_id': 'legacy-task', 'project_id': 'legacy', 'project_chat_id': legacy_chat,
                'bound_at': '2026-06-12T09:30:00Z', 'origin_absent': 'system',
            },
            'uno-task': {
                'task_id': 'uno-task', 'project_id': 'uno', 'project_chat_id': uno_chat,
                'bound_at': '2026-06-12T09:30:00Z', 'origin_absent': 'system',
            },
        },
    }), encoding='utf-8')
    monkeypatch.setattr(evidence, '_EVIDENCE_ROWS', 2)

    with TestClient(_make_server(withheld_root)) as client:
        def serve(route):
            url = urlsplit(route.request.url)
            assert route.request.method == 'GET'
            res = client.get(url.path + ('?' + url.query if url.query else ''))
            route.fulfill(status=res.status_code, body=res.content, content_type='application/json')

        for width, height, theme in _VIEWPORTS:
            page = ui['new_page'](viewport={'width': width, 'height': height}, color_scheme=theme)
            page.add_init_script(f"localStorage.setItem('ouroboros.theme','{theme}')")
            page.route('**/api/chat/history*', serve)
            page.route('**/api/chat/archive*', serve)
            page.goto(ui['url'], wait_until='domcontentloaded')
            page.get_by_role('button', name='Open read-only archive').click()
            modal = page.get_by_role('dialog', name='Incomplete chat archive')
            select = modal.get_by_role('combobox', name='Saved room')
            expect(select).to_have_class('ui-control')
            expect(select).to_have_attribute('aria-describedby', 'main-archive-room-limits')
            limit_note = modal.locator('#main-archive-room-limits')
            expect(limit_note).to_be_visible()
            expect(limit_note).to_contain_text('Some saved rooms could not be verified and were withheld.')
            expect(select.locator('option')).to_have_count(2)
            _assert_no_horizontal_overflow(page, modal)
            page.screenshot(path=str(out / f'withheld-{width}-{theme}.png'), animations='disabled')
            page.close()

    # Case 2: Corrupt bindings file -> bindings_unavailable shown even when only Main is listed,
    # and also beside the Saved room select when a non-binding room survives via Main notice.
    bindings_root = tmp_path / 'bindings-unavailable'
    (bindings_root / 'state').mkdir(parents=True, exist_ok=True)
    (bindings_root / 'state' / 'projects.json.committed').write_bytes(b'')
    (bindings_root / 'state' / 'project_task_bindings.json').write_text('{not valid json', encoding='utf-8')
    ds.append(bindings_root, 'chat', {'direction': 'in', 'ts': '2026-06-12T09:30:00Z', 'chat_id': 1,
                                      'text': 'Main only note.'})
    with TestClient(_make_server(bindings_root)) as client:
        def serve(route):
            url = urlsplit(route.request.url)
            assert route.request.method == 'GET'
            res = client.get(url.path + ('?' + url.query if url.query else ''))
            route.fulfill(status=res.status_code, body=res.content, content_type='application/json')

        for width, height, theme in [(1440, 900, 'dark'), (390, 844, 'light')]:
            page = ui['new_page'](viewport={'width': width, 'height': height}, color_scheme=theme)
            page.add_init_script(f"localStorage.setItem('ouroboros.theme','{theme}')")
            page.route('**/api/chat/history*', serve)
            page.route('**/api/chat/archive*', serve)
            page.goto(ui['url'], wait_until='domcontentloaded')
            page.get_by_role('button', name='Open read-only archive').click()
            modal = page.get_by_role('dialog', name='Incomplete chat archive')
            expect(modal.locator('.room-archive-picker')).to_be_hidden()
            limit_note = modal.locator('#main-archive-room-limits')
            expect(limit_note).to_be_visible()
            expect(limit_note).to_contain_text(
                'Task bindings could not be read; some saved rooms and task-linked replies are unavailable.'
            )
            expect(modal).to_contain_text('Main only note.')
            _assert_no_horizontal_overflow(page, modal)
            page.screenshot(path=str(out / f'bindings-main-only-{width}-{theme}.png'), animations='disabled')
            page.close()

    # Now add a notice-evidenced historical room so both Saved room select and bindings_unavailable show together.
    meadow_chat = registry.project_chat_id('meadow')
    ds.append(bindings_root, 'chat', {**host, 'type': 'project_started', 'project_id': 'meadow',
                                      'project_name': 'Meadow archive', 'text': 'Meadow archive'})
    ds.append(bindings_root, 'chat', {'direction': 'in', 'ts': '2026-06-12T09:32:00Z', 'chat_id': meadow_chat,
                                      'text': 'Meadow owner note.'})
    with TestClient(_make_server(bindings_root)) as client:
        def serve(route):
            url = urlsplit(route.request.url)
            assert route.request.method == 'GET'
            res = client.get(url.path + ('?' + url.query if url.query else ''))
            route.fulfill(status=res.status_code, body=res.content, content_type='application/json')

        for width, height, theme in [(1440, 900, 'light'), (390, 844, 'dark')]:
            page = ui['new_page'](viewport={'width': width, 'height': height}, color_scheme=theme)
            page.add_init_script(f"localStorage.setItem('ouroboros.theme','{theme}')")
            page.route('**/api/chat/history*', serve)
            page.route('**/api/chat/archive*', serve)
            page.goto(ui['url'], wait_until='domcontentloaded')
            page.get_by_role('button', name='Open read-only archive').click()
            modal = page.get_by_role('dialog', name='Incomplete chat archive')
            select = modal.get_by_role('combobox', name='Saved room')
            expect(select).to_have_class('ui-control')
            expect(select).to_have_attribute('aria-describedby', 'main-archive-room-limits')
            limit_note = modal.locator('#main-archive-room-limits')
            expect(limit_note).to_be_visible()
            expect(limit_note).to_contain_text(
                'Task bindings could not be read; some saved rooms and task-linked replies are unavailable.'
            )
            select.select_option(str(meadow_chat))
            expect(modal).to_contain_text('Meadow owner note.')
            _assert_no_horizontal_overflow(page, modal)
            page.screenshot(path=str(out / f'bindings-with-room-{width}-{theme}.png'), animations='disabled')
            page.close()
