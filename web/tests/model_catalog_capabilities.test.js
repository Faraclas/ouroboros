// Step 5 UI contract tests: on-demand catalog refresh with probe=true, discovered
// context tier presets, room model capability summary + Update catalog button, and
// primary supported reasoning_efforts highlighting/hints on the composer Effort strip.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

import { ElementStub } from './chat_dom_fixture.js';
import { installCardDom } from './helpers/card_dom.js';
import { mount } from './composer_controls_fixture.js';
import {
    MODEL_CATALOG_REFRESH_TIMEOUT_MS,
    formatCatalogRefreshStatus,
    formatCatalogRefreshTimeoutStatus,
    isCatalogProbeRefreshRunning,
    mergeModelCatalog,
    refreshModelCatalog,
} from '../modules/settings_catalog.js';
import {
    contextTierPresets,
    createModelRolesEditor,
    formatReasoningEfforts,
    modelCapabilitiesLine,
} from '../modules/model_roles.js';
import { createRoomModel } from '../modules/room_model.js';

function makeDoc() {
    const body = new ElementStub('body');
    const byId = new Map();
    const listeners = new Map();
    const doc = {
        body,
        createElement(tag) { return new ElementStub(tag, doc); },
        getElementById(id) { return byId.get(id) || body.querySelector(`#${id}`); },
        register(id, el) { el.id = id; byId.set(id, el); body.appendChild(el); return el; },
        addEventListener(type, fn) { if (!listeners.has(type)) listeners.set(type, []); listeners.get(type).push(fn); },
        removeEventListener(type, fn) { listeners.set(type, (listeners.get(type) || []).filter((f) => f !== fn)); },
        dispatchEvent(ev) { for (const fn of listeners.get(ev.type) || []) fn(ev); },
    };
    return doc;
}

test('settings.js passes probe:true only on explicit Refresh Model Catalog click, never on passive reload', async () => {
    const src = await readFile(new URL('../modules/settings.js', import.meta.url), 'utf8');
    assert.match(src, /btn-refresh-model-catalog'\)\.addEventListener\('click',[\s\S]*?refreshModelCatalog\(\{ button: event\.currentTarget, probe: true \}\)/);
    assert.match(src, /reloadSettingsWithFeedback[\s\S]*?refreshModelCatalog\(\{ button: byId\('btn-refresh-model-catalog'\) \}\)/);
});

test('refreshModelCatalog uses GET by default and POST /api/model-catalog/refresh when probe:true', async () => {
    const prevDoc = globalThis.document;
    const prevFetch = globalThis.fetch;
    const prevCustomEvent = globalThis.CustomEvent;
    const doc = makeDoc();
    const statusEl = doc.register('settings-model-catalog-status', new ElementStub('span', doc));
    const listEl = doc.register('settings-model-catalog', new ElementStub('datalist', doc));
    listEl.options = [];
    const btn = new ElementStub('button', doc);
    const calls = [];
    const broadcasted = [];
    doc.addEventListener('settings-model-catalog:updated', (ev) => broadcasted.push(ev.detail));
    globalThis.document = doc;
    globalThis.CustomEvent = class { constructor(type, init = {}) { this.type = type; this.detail = init.detail; } };
    globalThis.fetch = async (url, init = {}) => {
        calls.push({ url, init });
        return {
            ok: true,
            status: 200,
            async json() {
                return {
                    items: [{
                        provider_id: 'openai-compatible', provider: 'GitHub Copilot', id: 'claude-opus-5.5',
                        value: 'openai-compatible::claude-opus-5.5', label: 'GitHub Copilot · Claude Opus 5.5',
                        context_window: 1000000, max_input_tokens: 983040, max_output_tokens: 65536,
                        pricing_tiers: { default: 200000, long_context: 983040 },
                        reasoning_efforts: ['low', 'medium', 'high', 'max'],
                    }],
                    errors: [],
                    model_sources: [],
                    refresh_summary: { ok: true, updated: 1, probed: 1 },
                };
            },
        };
    };
    try {
        assert.equal(MODEL_CATALOG_REFRESH_TIMEOUT_MS, 60000);
        await refreshModelCatalog({ button: btn });
        assert.equal(calls[0].url, '/api/model-catalog');
        assert.equal(calls[0].init.method, undefined);
        assert.equal(statusEl.textContent, 'Loaded 1 models.');

        await refreshModelCatalog({ button: btn, probe: true });
        assert.equal(calls[1].url, '/api/model-catalog/refresh');
        assert.equal(calls[1].init.method, 'POST');
        assert.deepEqual(JSON.parse(calls[1].init.body), { probe_thinking: true });
        assert.equal(statusEl.textContent, 'Updated catalog: 1 models (1 probed).');
        assert.equal(broadcasted[1].items[0].pricing_tiers.default, 200000);
        assert.deepEqual(broadcasted[1].items[0].reasoning_efforts, ['low', 'medium', 'high', 'max']);
    } finally {
        globalThis.document = prevDoc;
        globalThis.fetch = prevFetch;
        globalThis.CustomEvent = prevCustomEvent;
    }
});

test('mergeModelCatalog preserves capability metadata through partial updates', () => {
    const prev = {
        items: [{
            value: 'openai-compatible::claude-opus-5.5', id: 'claude-opus-5.5',
            context_window: 1000000, max_input_tokens: 983040, max_output_tokens: 65536,
            pricing_tiers: { default: 200000, long_context: 983040 },
            reasoning_efforts: ['low', 'medium', 'high', 'max'],
            reasoning_off_supported: false, capability_source: 'copilot_catalog',
        }],
    };
    const merged = mergeModelCatalog(prev, { items: [], errors: [{ provider_id: 'other', error: 'timeout' }] });
    assert.equal(merged.items.length, 1);
    assert.deepEqual(merged.items[0].pricing_tiers, { default: 200000, long_context: 983040 });
    assert.deepEqual(merged.items[0].reasoning_efforts, ['low', 'medium', 'high', 'max']);
    assert.equal(merged.items[0].context_window, 1000000);
    assert.equal(merged.items[0].max_output_tokens, 65536);
});

test('formatCatalogRefreshStatus reports failed/partial refresh_summary honestly across settings_catalog and room_model', async () => {
    const sampleItem = {
        value: 'openai-compatible@azure-openai::gpt-6.2-sol',
        id: 'gpt-6.2-sol',
        context_window: 400000,
    };

    const unsaved = formatCatalogRefreshStatus({
        items: [sampleItem],
        errors: [],
        refresh_summary: {
            ok: false, saved: false, errors: ['permission denied'],
            probed: 0, probed_confirmed: 0, probed_failed: 0,
        },
    }, { probe: true });
    assert.equal(unsaved.tone, 'warn');
    assert.doesNotMatch(unsaved.text, /Updated catalog/);
    assert.match(unsaved.text, /could not be saved/);
    assert.match(unsaved.text, /permission denied/);
    assert.match(unsaved.text, /1 model kept/);

    const partialProbes = formatCatalogRefreshStatus({
        items: [sampleItem, { value: 'openai-compatible::m2', id: 'm2' }],
        errors: [],
        refresh_summary: {
            ok: false, saved: true, errors: ['429 rate limit'],
            probed: 1, probed_confirmed: 1, probed_failed: 2,
        },
    }, { probe: true });
    assert.equal(partialProbes.tone, 'warn');
    assert.doesNotMatch(partialProbes.text, /Updated catalog/);
    assert.match(partialProbes.text, /1 confirmed, 2 failed/);
    assert.match(partialProbes.text, /429 rate limit/);
    assert.match(partialProbes.text, /2 models kept/);

    const partialOkFlag = formatCatalogRefreshStatus({
        items: [sampleItem],
        errors: [],
        refresh_summary: {
            ok: true, saved: true, errors: [],
            probed: 2, probed_confirmed: 2, probed_failed: 1,
        },
    }, { probe: true });
    assert.equal(partialOkFlag.tone, 'warn');
    assert.doesNotMatch(partialOkFlag.text, /Updated catalog/);
    assert.match(partialOkFlag.text, /2 confirmed, 1 failed/);

    // Verify both refreshModelCatalog (settings_catalog.js) and createRoomModel (room_model.js) surface warn tone and keep items.
    const prevDoc = globalThis.document;
    const prevFetch = globalThis.fetch;
    const prevCustomEvent = globalThis.CustomEvent;
    const doc = makeDoc();
    const statusEl = doc.register('settings-model-catalog-status', new ElementStub('span', doc));
    const listEl = doc.register('settings-model-catalog', new ElementStub('datalist', doc));
    listEl.options = [];
    globalThis.document = doc;
    globalThis.CustomEvent = class { constructor(type, init = {}) { this.type = type; this.detail = init.detail; } };
    globalThis.fetch = async () => ({
        ok: true,
        status: 200,
        async json() {
            return {
                items: [sampleItem],
                errors: [],
                model_sources: [],
                refresh_summary: {
                    ok: false, saved: false, errors: ['disk full'],
                    probed: 1, probed_confirmed: 1, probed_failed: 1,
                },
            };
        },
    });
    try {
        const res = await refreshModelCatalog({ button: new ElementStub('button', doc), probe: true });
        assert.equal(res.items.length, 1);
        assert.equal(statusEl.dataset.tone, 'warn');
        assert.doesNotMatch(statusEl.textContent, /Updated catalog/);
        assert.match(statusEl.textContent, /disk full/);
        assert.match(statusEl.textContent, /1 confirmed, 1 failed/);

        const rm = createRoomModel({ projectId: '', doc });
        doc.body.appendChild(rm.root);
        rm.sync({ model: sampleItem.value, use_local: false, credential_profile_id: '' }, { context_window: 400000 });
        rm.root.querySelector('[data-room-model-update-catalog]').click();
        await new Promise((r) => setTimeout(r, 10));
        const rmStatus = rm.root.children.find((el) => el.getAttribute?.('role') === 'status');
        assert.ok(rmStatus);
        assert.equal(rmStatus.dataset.tone, 'warn');
        assert.doesNotMatch(rmStatus.textContent, /Updated catalog/);
        assert.match(rmStatus.textContent, /disk full/);
        assert.match(rmStatus.textContent, /1 confirmed, 1 failed/);
        rm.destroy();
    } finally {
        globalThis.document = prevDoc;
        globalThis.fetch = prevFetch;
        globalThis.CustomEvent = prevCustomEvent;
    }
});

test('modelCapabilitiesLine and contextTierPresets convert input tiers to total Window with reserve and never save raw input as total', () => {
    assert.equal(formatReasoningEfforts(['low', 'medium', 'high', 'xhigh', 'max']), 'Low–Max');
    assert.equal(formatReasoningEfforts(['low', 'medium', 'high', 'max']), 'Low, Medium, High, Max');
    assert.equal(formatReasoningEfforts(['low', 'high']), 'Low, High');
    assert.equal(
        modelCapabilitiesLine({
            context_window: 1000000, max_input_tokens: 983040, max_output_tokens: 65536,
            reasoning_efforts: ['low', 'medium', 'high', 'xhigh', 'max'],
        }),
        'Context: 1M (983K input) · Max output: 66K · Thinking: Low–Max',
    );

    // Without reserve, input-only thresholds are never emitted as raw total Window values.
    assert.deepEqual(
        contextTierPresets({
            pricing_tiers: { default: 200000, long_context: 983040 },
            max_input_tokens: 983040,
        }, null),
        [],
    );
    // Exact total context_window is still emitted even without reserve.
    assert.deepEqual(
        contextTierPresets({
            context_window: 1000000,
            pricing_tiers: { default: 200000 },
        }, null).map(({ value, label }) => ({ value, label })),
        [
            { value: 0, label: 'Auto' },
            { value: 1000000, label: '1M total' },
        ],
    );

    // With reserve=65536, 200K input converts to 265,536 total (200,000 usable input + 65,536 reply reserve).
    const withReserve = contextTierPresets({
        context_window: 1048576,
        pricing_tiers: { default: 200000, long_context: 983040 },
        max_input_tokens: 983040,
    }, { window: { reserve: 65536 } });
    assert.deepEqual(
        withReserve.map(({ value, label }) => ({ value, label })),
        [
            { value: 0, label: 'Auto' },
            { value: 265536, label: '200K input' },
            { value: 1048576, label: '1.05M total' },
        ],
    );
    assert.equal(
        withReserve[1].title,
        'Sets Window to 265,536 total (200,000 usable input + 65,536 reply reserve)',
    );
    assert.equal(
        withReserve[2].title,
        'Sets Window to 1,048,576 total (983,040 usable input + 65,536 reply reserve)',
    );
    assert.deepEqual(contextTierPresets({ id: 'unknown-model' }, null), []);
});

test('clicking 200K input preset in model_roles sets Window to 265536 total (200000 usable input + 65536 reserve)', async () => {
    const dom = installCardDom();
    const { doc } = dom;
    const rawCreate = doc.createElement;
    doc.createElement = (tag) => {
        const el = rawCreate(tag);
        el.dispatchEvent = (ev) => el.dispatch(ev?.type || 'input');
        el.validity = { badInput: false };
        Object.defineProperty(el, 'isConnected', { get: () => true, configurable: true });
        return el;
    };
    doc.defaultView = dom.win;
    doc.getElementById = (id) => doc.body.querySelector(`[id="${id}"]`);
    doc.addEventListener = () => {};
    doc.removeEventListener = () => {};
    const hostEl = doc.createElement('div');
    hostEl.setAttribute('id', 'test-roles-host');
    doc.body.appendChild(hostEl);
    const prevFetch = globalThis.fetch;
    globalThis.fetch = async (url) => {
        if (String(url).includes('response_limit_preview=1')) {
            return {
                ok: true,
                status: 200,
                async json() {
                    return {
                        route: { provider: 'openai-compatible', model: 'claude-opus-5.5', base_url: 'https://api.githubcopilot.com' },
                        response_limit: { max_output_tokens: 65536, source: 'provider_metadata', stale: false, route_fp: 'fp-copilot' },
                        window: { reserve: 65536, text: 'Window 1,048,576 total (983,040 usable input + 65,536 reply reserve).' },
                    };
                },
            };
        }
        return { ok: true, status: 200, async json() { return { items: [], errors: [], model_sources: [] }; } };
    };
    try {
        const fakeStore = { snapshot: {}, accountsKnown: true, subscribe: () => () => {} };
        const editor = createModelRolesEditor({ hostId: 'test-roles-host', store: fakeStore, doc: () => doc, showContext: true });
        editor.load(
            {
                OUROBOROS_MODEL: 'openai-compatible::claude-opus-5.5',
                OPENAI_COMPATIBLE_BASE_URL: 'https://api.githubcopilot.com',
                OPENAI_COMPATIBLE_API_KEY: 'ghu_secret',
            },
            {
                providerProfiles: {},
                modelSlots: [{ slot: 'main', settingKey: 'OUROBOROS_MODEL', inputId: 's-model-main', label: 'Main' }],
            },
        );
        editor.adoptCatalog({
            items: [{
                value: 'openai-compatible::claude-opus-5.5',
                id: 'claude-opus-5.5',
                context_window: 1048576,
                max_input_tokens: 983040,
                max_output_tokens: 65536,
                pricing_tiers: { default: 200000, long_context: 983040 },
            }],
            errors: [],
            model_sources: [],
        });
        await new Promise((r) => setTimeout(r, 20));

        const presetBtn = hostEl.querySelector('[data-context-preset="265536"]');
        assert.ok(presetBtn, 'expected 200K input preset with total value 265536');
        assert.equal(presetBtn.textContent, '200K input');
        assert.match(presetBtn.getAttribute('title') || '', /265,536 total \(200,000 usable input \+ 65,536 reply reserve\)/);

        presetBtn.dispatch('click');
        const contextField = doc.getElementById('s-model-main-context');
        assert.equal(contextField.value, '265536');
        assert.equal(editor.collect().OUROBOROS_MODEL_CONTEXT_WINDOWS.main, 265536);
        assert.equal(265536 - 65536, 200000);

        // Clicking the preset preserves the same keyed button instance (keyboard focus stays intact).
        const stillSameBtn = hostEl.querySelector('[data-context-preset="265536"]');
        assert.equal(stillSameBtn, presetBtn);
        assert.equal(stillSameBtn.getAttribute('aria-pressed'), 'true');

        // Unequal total (1,050,000) vs max_input_tokens (922,000) + 65,536 reserve caps preset at min(total, input+reserve) = 987,536.
        const capped = contextTierPresets(
            { context_window: 1050000, max_input_tokens: 922000 },
            { window: { reserve: 65536 } },
        );
        assert.ok(capped.every((p) => p.value <= 922000 + 65536));
        assert.ok(capped.some((p) => p.value === 987536));
        editor.destroy();
    } finally {
        globalThis.fetch = prevFetch;
        dom.restore();
    }
});

test('composer Effort capsule keeps actionable labels at readable contrast, preserves helper bounds, and explains levels in hint', async () => {
    const m = mount();
    m.control.syncState({
        effort_range: { min: 'low', recommended: 'high', max: 'ultra' },
        primary_model_capabilities: {
            reasoning_efforts: ['low', 'medium', 'high'],
            reasoning_off_supported: false,
            capability_source: 'foundry_registry+probe',
        },
    });
    assert.deepEqual(
        m.segs.map((seg) => [seg.dataset.effortSeg, seg.dataset.primarySupported]),
        [
            ['none', 'false'], ['low', 'true'], ['medium', 'true'], ['high', 'true'],
            ['xhigh', 'false'], ['max', 'false'], ['ultra', 'false'],
        ],
    );
    const hintText = () => m.el.querySelector('.ui-hint-text').textContent;
    assert.match(hintText(), /Primary supports: Low–High\./);
    assert.doesNotMatch(hintText(), /does not advertise/);

    // Helper bounds stay 100% interactive across all 7 tiers.
    m.headClick(0);
    m.key('max', 'End');
    assert.equal(m.control.shown().max, 6);

    // Moving primary to an unsupported tier (Max) shows an honest adaptation note.
    m.control.syncState({
        effort_range: { min: 'low', recommended: 'max', max: 'ultra' },
        primary_model_capabilities: {
            reasoning_efforts: ['low', 'medium', 'high'],
            reasoning_off_supported: false,
        },
    });
    assert.match(hintText(), /Primary supports: Low–High\./);
    assert.match(hintText(), /Primary model does not advertise Max \(adapts on send\)\./);

    // Clearing capabilities removes data-primary-supported.
    m.control.syncState({ effort_range: { min: 'low', recommended: 'medium', max: 'high' } });
    assert.deepEqual(m.segs.map((seg) => seg.dataset.primarySupported), Array(7).fill(undefined));
    assert.equal(hintText(), 'Primary effort; helpers between Low and High.');

    const css = await readFile(new URL('../style.css', import.meta.url), 'utf8');
    // Operable Effort labels must not be dimmed with low opacity; selected pill uses soft-crimson tone pair.
    assert.doesNotMatch(css, /\.chat-effort-seg\[[^\]]*data-primary-supported="false"[^\]]*\][^{]*\{[^}]*opacity\s*:/);
    assert.match(css, /\.chat-effort-seg\[data-rec="true"\]\s*\{[^}]*color:\s*var\(--tone-crimson-soft-ink\)/);
    assert.match(css, /\.chat-effort-rec\s*\{[^}]*background:\s*var\(--tone-crimson-soft\)/);
});

test('Effort capsule labels meet WCAG AA 4.5:1 across dark and light themes in default and Viper palettes', async () => {
    const uiCss = await readFile(new URL('../ui.css', import.meta.url), 'utf8');
    const viperCss = await readFile(new URL('../viper-palette.css', import.meta.url), 'utf8');
    const stripComments = (src) => src.replace(/\/\*[\s\S]*?\*\//g, '');
    const parseBlock = (src, selector) => {
        const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        const re = new RegExp(`(?:^|\\n)\\s*${escaped}\\s*\\{([^}]*)\\}`, 'm');
        const match = stripComments(src).match(re);
        assert.ok(match, `expected CSS block ${selector}`);
        const vars = {};
        for (const [, name, val] of match[1].matchAll(/(--[a-z0-9-]+)\s*:\s*([^;]+);/g)) {
            vars[name] = val.trim();
        }
        return vars;
    };
    const resolveVar = (vars, expr, depth = 0) => {
        assert.ok(depth < 10, `circular var: ${expr}`);
        return expr.replace(/var\(\s*(--[a-z0-9-]+)\s*\)/g, (_, name) => {
            assert.ok(name in vars, `missing token ${name}`);
            return resolveVar(vars, vars[name], depth + 1);
        });
    };
    const parseColor = (raw) => {
        const s = raw.trim();
        if (s.startsWith('#')) {
            const h = s.slice(1);
            return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16), 1];
        }
        const m = s.match(/^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)$/);
        assert.ok(m, `unsupported color: ${raw}`);
        return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])];
    };
    const over = (fg, bg) => {
        const a = fg[3] + bg[3] * (1 - fg[3]);
        return [
            (fg[0] * fg[3] + bg[0] * bg[3] * (1 - fg[3])) / a,
            (fg[1] * fg[3] + bg[1] * bg[3] * (1 - fg[3])) / a,
            (fg[2] * fg[3] + bg[2] * bg[3] * (1 - fg[3])) / a,
            a,
        ];
    };
    const lum = ([r, g, b]) => {
        const c = (v) => { const n = v / 255; return n <= 0.03928 ? n / 12.92 : ((n + 0.055) / 1.055) ** 2.4; };
        return 0.2126 * c(r) + 0.7152 * c(g) + 0.0722 * c(b);
    };
    const contrast = (fg, bg) => {
        const l1 = lum(over(fg, bg));
        const l2 = lum(bg);
        return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    };

    const uiDark = parseBlock(uiCss, ':root');
    const uiLight = { ...uiDark, ...parseBlock(uiCss, ':root[data-theme="light"]') };
    const viperDark = { ...uiDark, ...parseBlock(viperCss, ':root:root') };
    const viperLight = { ...uiLight, ...parseBlock(viperCss, ':root:root'), ...parseBlock(viperCss, ':root:root[data-theme="light"]') };

    for (const [name, vars] of [
        ['default-dark', uiDark],
        ['default-light', uiLight],
        ['viper-dark', viperDark],
        ['viper-light', viperLight],
    ]) {
        const tok = (k) => parseColor(resolveVar(vars, `var(${k})`));
        const capsuleBg = over(tok('--surface-capsule'), tok('--bg-primary'));
        const bandBg = over(tok('--accent-10'), capsuleBg);
        const recOutBg = over(tok('--tone-crimson-soft'), capsuleBg);
        const recInBg = over(tok('--tone-crimson-soft'), bandBg);

        assert.ok(contrast(tok('--text-secondary'), capsuleBg) >= 4.5, `${name} default/out-of-band seg below 4.5:1`);
        assert.ok(contrast(tok('--text-primary'), bandBg) >= 4.5, `${name} in-band seg below 4.5:1`);
        assert.ok(contrast(tok('--tone-crimson-soft-ink'), recOutBg) >= 4.5, `${name} rec outside band below 4.5:1`);
        assert.ok(contrast(tok('--tone-crimson-soft-ink'), recInBg) >= 4.5, `${name} rec inside band below 4.5:1`);
    }
});

test('slow catalog refresh reports unconfirmed on timeout, rejoins without a second POST, and updates both controls on completion', async () => {
    const prevDoc = globalThis.document;
    const prevFetch = globalThis.fetch;
    const prevCustomEvent = globalThis.CustomEvent;
    const doc = makeDoc();
    const statusEl = doc.register('settings-model-catalog-status', new ElementStub('span', doc));
    const listEl = doc.register('settings-model-catalog', new ElementStub('datalist', doc));
    listEl.options = [];
    const btn = new ElementStub('button', doc);
    const broadcasted = [];
    doc.addEventListener('settings-model-catalog:updated', (ev) => broadcasted.push(ev.detail));
    globalThis.document = doc;
    globalThis.CustomEvent = class { constructor(type, init = {}) { this.type = type; this.detail = init.detail; } };

    let resolvePost;
    const posts = [];
    globalThis.fetch = (url, init = {}) => {
        posts.push({ url, init });
        return new Promise((resolve) => { resolvePost = resolve; });
    };

    try {
        // 1) Settings starts a slow refresh that exceeds the local wait budget.
        const firstOutcome = await refreshModelCatalog({ button: btn, probe: true, timeoutMs: 20 });
        assert.equal(posts.length, 1);
        assert.equal(firstOutcome.unconfirmed, true);
        assert.equal(firstOutcome.in_flight, true);
        assert.equal(isCatalogProbeRefreshRunning(), true);
        assert.equal(btn.disabled, false);
        assert.equal(statusEl.dataset.tone, 'warn');
        assert.match(statusEl.textContent, /still running/i);
        assert.match(statusEl.textContent, /unconfirmed/i);
        assert.doesNotMatch(statusEl.textContent, /failed/i);
        assert.equal(broadcasted.length, 0, 'unconfirmed timeout must not broadcast a fake transport failure');

        // 2) Room model opened while refresh is running sees it and rejoins without sending a second POST.
        let rmRefreshed = 0;
        const rm = createRoomModel({
            projectId: '', doc, catalogRefreshTimeoutMs: 200,
            onCatalogRefreshed() { rmRefreshed += 1; },
        });
        doc.body.appendChild(rm.root);
        rm.sync(
            { model: 'openai-compatible@azure-openai::gpt-6.2-sol', use_local: false, credential_profile_id: '' },
            { context_window: 400000, capability_source: 'foundry_registry' },
        );
        const rmBtn = rm.root.querySelector('[data-room-model-update-catalog]');
        const rmStatus = rm.root.children.find((el) => el.getAttribute?.('role') === 'status');
        assert.equal(rmBtn.textContent, 'Join catalog update');

        // Both Settings and Room Model rejoin the existing in-flight refresh.
        const rejoinedSettings = refreshModelCatalog({ button: btn, probe: true, timeoutMs: 500 });
        rmBtn.click();
        assert.equal(posts.length, 1, 'rejoining from both controls must not queue a second POST');
        assert.match(statusEl.textContent, /Rejoining/i);
        assert.match(rmStatus.textContent, /Rejoining/i);

        // 3) Single backend POST finally completes: both controls settle cleanly.
        resolvePost({
            ok: true,
            status: 200,
            async json() {
                return {
                    items: [{
                        value: 'openai-compatible@azure-openai::gpt-6.2-sol',
                        id: 'gpt-6.2-sol',
                        context_window: 400000,
                        max_output_tokens: 128000,
                        reasoning_efforts: ['low', 'medium', 'high'],
                        capability_source: 'foundry_registry+probe',
                    }],
                    errors: [],
                    model_sources: [],
                    refresh_summary: { ok: true, updated: 1, probed: 1, probed_confirmed: 1, probed_failed: 0 },
                };
            },
        });
        const settled = await rejoinedSettings;
        await new Promise((r) => setTimeout(r, 10));
        assert.equal(posts.length, 1);
        assert.equal(isCatalogProbeRefreshRunning(), false);
        assert.equal(settled.items.length, 1);
        assert.equal(statusEl.dataset.tone, 'ok');
        assert.match(statusEl.textContent, /Updated catalog: 1 models \(1 probed\)/);
        assert.equal(broadcasted.length, 1);
        assert.equal(rmRefreshed, 1);
        assert.equal(rmBtn.textContent, 'Update catalog');
        assert.equal(rmStatus.dataset.tone, 'ok');
        assert.match(rm.root.querySelector('[data-room-model-capabilities]').textContent, /Thinking: Low–High/);

        // 4) Room model hitting its own timeout reports unconfirmed and still applies completion automatically.
        let resolveSecond;
        globalThis.fetch = (url, init = {}) => {
            posts.push({ url, init });
            return new Promise((resolve) => { resolveSecond = resolve; });
        };
        const rm2 = createRoomModel({
            projectId: '', doc, catalogRefreshTimeoutMs: 20,
            onCatalogRefreshed() { rmRefreshed += 1; },
        });
        doc.body.appendChild(rm2.root);
        const rm2Btn = rm2.root.querySelector('[data-room-model-update-catalog]');
        const rm2Status = rm2.root.children.find((el) => el.getAttribute?.('role') === 'status');
        rm2Btn.click();
        await new Promise((r) => setTimeout(r, 40));
        assert.equal(posts.length, 2);
        assert.equal(rm2Status.dataset.tone, 'warn');
        assert.match(rm2Status.textContent, /unconfirmed/i);
        assert.doesNotMatch(rm2Status.textContent, /failed/i);
        assert.equal(rm2Btn.disabled, false);
        assert.equal(rm2Btn.textContent, 'Join catalog update');

        resolveSecond({
            ok: true,
            status: 200,
            async json() {
                return {
                    items: [{ value: 'openai-compatible::m2', id: 'm2' }],
                    errors: [],
                    model_sources: [],
                    refresh_summary: { ok: true, updated: 1, probed: 0, probed_confirmed: 0, probed_failed: 0 },
                };
            },
        });
        await new Promise((r) => setTimeout(r, 15));
        assert.equal(isCatalogProbeRefreshRunning(), false);
        assert.equal(rm2Status.dataset.tone, 'ok');
        assert.match(rm2Status.textContent, /Updated catalog: 1 models/);
        assert.equal(rm2Btn.textContent, 'Update catalog');
        rm.destroy();
        rm2.destroy();
    } finally {
        globalThis.document = prevDoc;
        globalThis.fetch = prevFetch;
        globalThis.CustomEvent = prevCustomEvent;
    }
});

test('room_model displays 1-line capability summary, Not probed yet for unprobed Foundry, and Update catalog POSTs refresh', async () => {
    const prevFetch = globalThis.fetch;
    const prevDoc = globalThis.document;
    const doc = makeDoc();
    globalThis.document = doc;
    const posts = [];
    let refreshedCount = 0;
    globalThis.fetch = async (url, init = {}) => {
        if (url === '/api/model-catalog/refresh') {
            posts.push({ url, init });
            return {
                ok: true,
                status: 200,
                async json() {
                    return {
                        items: [{
                            value: 'openai-compatible@azure-openai::gpt-6.2-sol',
                            id: 'gpt-6.2-sol',
                            context_window: 400000,
                            max_output_tokens: 128000,
                            reasoning_efforts: ['low', 'medium', 'high'],
                            capability_source: 'foundry_registry+probe',
                        }],
                        errors: [],
                        model_sources: [],
                        refresh_summary: { ok: true, updated: 1, probed: 1 },
                    };
                },
            };
        }
        return { ok: true, status: 200, async json() { return {}; } };
    };
    try {
        const rm = createRoomModel({
            projectId: '', doc, onCatalogRefreshed() { refreshedCount += 1; },
        });
        doc.body.appendChild(rm.root);
        const capsEl = rm.root.querySelector('[data-room-model-capabilities]');
        const updateBtn = rm.root.querySelector('[data-room-model-update-catalog]');
        assert.ok(capsEl);
        assert.ok(updateBtn);
        assert.equal(updateBtn.textContent, 'Update catalog');

        // Unprobed Foundry model shows "Not probed yet"
        rm.sync(
            { model: 'openai-compatible@azure-openai::gpt-6.2-sol', use_local: false, credential_profile_id: '' },
            { context_window: 400000, capability_source: 'foundry_registry' },
        );
        assert.equal(capsEl.hidden, false);
        assert.match(capsEl.textContent, /Context: 400K/);
        assert.match(capsEl.textContent, /Not probed yet/);

        // Explicit click on Update catalog sends POST /api/model-catalog/refresh { probe_thinking: true }
        updateBtn.click();
        await new Promise((r) => setTimeout(r, 10));
        assert.equal(posts.length, 1);
        assert.equal(posts[0].init.method, 'POST');
        assert.deepEqual(JSON.parse(posts[0].init.body), { probe_thinking: true });
        assert.equal(refreshedCount, 1);
        assert.match(capsEl.textContent, /Thinking: Low–High/);
        rm.destroy();
    } finally {
        globalThis.fetch = prevFetch;
        globalThis.document = prevDoc;
    }
});

test('model_roles editor exposes capability line and clickable context presets', async () => {
    const html = await readFile(new URL('../modules/model_roles.js', import.meta.url), 'utf8');
    assert.match(html, /data-model-capabilities/);
    assert.match(html, /data-context-presets/);
    assert.match(html, /data-context-preset=/);
    assert.equal(typeof createModelRolesEditor, 'function');
});
