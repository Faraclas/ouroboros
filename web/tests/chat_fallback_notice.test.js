import assert from 'node:assert/strict';
import test from 'node:test';
import { installDom, restoreDom, walkCard } from './chat_dom_fixture.js';
import { createChatInstance } from '../modules/chat.js';
import { clearStickyCardState } from '../modules/chat_activity.js';
import { recordFallbackNotice } from '../modules/chat_fallback_notice.js';

const TASK = 'fallback-turn';
const NAME = 'Check the route';
const SPOKEN = 'Reading the route facts first.';
const TS = '2026-12-15T00:00:00Z';
const fallbackText = 'Fallback: primary → alternate. The request did not reach the provider.';
const fallback = {
    task_id: TASK, role: 'system', system_type: 'host_progress', is_progress: true,
    narration: false, task_incident: 'model_lane_switch', ts: TS,
};
const notice = card => card.querySelector('[data-live-fallback-notice]');
const lines = card => notice(card).children.map(line => line.textContent);

function fixture(t, chatId, history = []) {
    const handlers = new Map();
    const env = installDom(async url => ({ ok: true, json: async () =>
        String(url).startsWith('/api/chat/history')
            ? { messages: history, window: { complete: true } }
            : { active_direct_turns: [] } }));
    let generation = 0;
    const instance = createChatInstance({
        ws: { on(type, fn) { handlers.set(type, fn); return () => handlers.delete(type); },
            isConnected: () => true, send() {} },
        state: { activePage: 'chat', projectChatIds: new Set(chatId === 1 ? [] : [chatId]), unreadCount: 0 },
        updateUnreadBadge() {}, chatId, idPrefix: 'chat', mountEl: env.mount, asPanel: chatId !== 1,
        stateSnapshots: { begin: () => ({ generation: ++generation, requestedAt: Date.now() }),
            gate() { return Promise.resolve(this.begin()); }, isCurrent: () => true, apply() {} },
    });
    t.after(() => { instance.destroy(); restoreDom(env.prior); });
    const messages = document.byId.get('chat-messages');
    return {
        instance,
        card: (id = TASK) => walkCard(messages, id),
        emit: msg => handlers.get('chat')({ chat_id: chatId, task_id: TASK, ts: TS, ...msg }),
    };
}

for (const [room, chatId] of [['Main', 1], ['Project', 8]]) {
    test(`${room}: only the typed fallback stays visible across collapse, expansion and completion`, t => {
        const f = fixture(t, chatId);
        f.emit({ role: 'assistant', is_progress: true, narration: true, suggested_name: NAME, content: SPOKEN });
        const card = f.card();
        assert.ok(card);
        assert.equal(notice(card).hidden, true, 'the normal turn has no visible notice');
        const text = `💬 ⚡ ${fallbackText}`;
        f.emit({ ...fallback, task_incident: undefined, content: text });
        f.emit({ ...fallback, task_incident: 'provider_recovery', content: text });
        assert.equal(notice(card).hidden, true, 'identical words do not stand in for the host incident fact');

        f.emit({ ...fallback, content: text });
        assert.deepEqual(lines(card), [fallbackText]);
        f.emit({ ...fallback, content: text });
        f.emit({ ...fallback, content: '⚡ Fallback: alternate → another route.' });
        assert.deepEqual(lines(card), [fallbackText, 'Fallback: alternate → another route.']);
        assert.equal(card.querySelector('[data-live-title]').textContent, NAME);
        assert.equal(card.querySelector('[data-live-activity]').textContent, SPOKEN);

        const disclosure = card.querySelector('[data-live-disclosure]');
        assert.equal(card.dataset.expanded, '0');
        assert.equal(notice(card).hidden, false);
        disclosure.click();
        assert.equal(card.dataset.expanded, '1');
        assert.equal(notice(card).hidden, false);
        disclosure.click();
        f.emit({ role: 'assistant', content: 'Finished on the alternate route.', task_terminal_status: 'completed', outcome_final: true });
        assert.equal(card.dataset.finished, '1');
        assert.equal(card.dataset.expanded, '0');
        assert.equal(notice(card).hidden, false);
    });

    test(`${room}: fresh history creates a collapsed, completed card with a deduplicated source notice`, async t => {
        const text = `💬 ⚡ ${fallbackText}`;
        const saved = { ...fallback, chat_id: chatId, text, history_id: 'progress:1',
            history_position: { source: 'progress:fixture', offset: 1 } };
        const f = fixture(t, chatId, [saved, { ...saved, history_id: 'progress:2',
            history_position: { source: 'progress:fixture', offset: 2 } }, {
            chat_id: chatId, task_id: TASK, role: 'assistant', text: 'Hello.', ts: '2026-12-15T00:00:01Z',
            task_terminal_status: 'completed', outcome_final: true, history_id: 'chat:3',
        }]);
        await f.instance.refreshHistory({ revision: 1 });
        const card = f.card();
        assert.ok(card, 'the fallback alone is enough work to show a card on a one-round turn');
        assert.equal(card.dataset.finished, '1');
        assert.equal(card.dataset.expanded, '0');
        assert.equal(notice(card).hidden, false);
        assert.deepEqual(lines(card), [fallbackText]);
        assert.equal(card.querySelector('[data-live-title]').textContent, 'Task activity');
        assert.equal(card.querySelector('[data-live-activity]').textContent, '');
        const line = notice(card).firstElementChild;
        await f.instance.refreshHistory({ revision: 2 });
        assert.equal(f.card(), card);
        assert.equal(notice(card).firstElementChild, line, 'history refresh keeps the existing line node');
    });
}

test('a linked child owns its own notice, not its parent', t => {
    const f = fixture(t, 1);
    f.emit({ role: 'assistant', is_progress: true, narration: true, content: SPOKEN });
    f.emit({ ...fallback, task_id: 'child', subagent_task_id: 'child', parent_task_id: TASK,
        delegation_role: 'subagent', subagent_role: 'Builder', subagent_event: 'progress', content: `⚡ ${fallbackText}` });
    const parent = f.card();
    const child = f.card('child');
    assert.ok(parent.contains(child));
    assert.equal(notice(parent).hidden, true);
    assert.deepEqual(lines(child), [fallbackText]);
    assert.equal(notice(child).hidden, false);
    assert.equal(child.querySelector('[data-live-activity]').textContent, '');
});

test('a late host exception is visible without reopening a completed card', t => {
    const f = fixture(t, 1);
    f.emit({ role: 'assistant', is_progress: true, narration: true, suggested_name: NAME, content: SPOKEN });
    f.emit({ role: 'assistant', content: 'Finished.', task_terminal_status: 'completed', outcome_final: true });
    const card = f.card();
    const phase = card.querySelector('[data-live-phase]').textContent;
    assert.equal(card.dataset.finished, '1');
    f.emit({ ...fallback, content: `⚡ ${fallbackText}` });
    assert.equal(f.card(), card);
    assert.equal(card.dataset.finished, '1');
    assert.equal(card.querySelector('[data-live-phase]').textContent, phase);
    assert.equal(card.querySelector('[data-live-activity]').textContent, SPOKEN);
    assert.equal(notice(card).hidden, false);
    assert.deepEqual(lines(card), [fallbackText]);
});

test('a fallback line is literal text and the card reset removes all old evidence', t => {
    const { prior } = installDom();
    t.after(() => restoreDom(prior));
    const el = document.createElement('div');
    const record = { fallbackNoticeEl: el };
    clearStickyCardState(record);
    assert.equal(el.hidden, true);
    const detail = 'Fallback: primary → alternate. <b>provider detail</b> & more';
    assert.equal(recordFallbackNotice(record, { ...fallback, text: `⚡ ${detail}` }), true);
    assert.equal(el.firstElementChild.textContent, detail);
    assert.equal(el.firstElementChild.querySelector('b'), null);
    assert.equal(el.hidden, false);
    clearStickyCardState(record);
    assert.deepEqual(record.fallbackNotices, []);
    assert.equal(el.firstElementChild, null);
    assert.equal(el.hidden, true);
    assert.equal(recordFallbackNotice(record, { ...fallback, text: `⚡ ${detail}` }), true, 'a new cycle can show the same sentence');
});
