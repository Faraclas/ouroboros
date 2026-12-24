/** One saved room primary, shared by the composer and Project details. No model is inferred from a catalog. */
import { apiClient, fetchJson } from './api_client.js';
import { createModelRolesEditor, MODEL_ACCOUNTS_KEY, modelCapabilitiesLine } from './model_roles.js';
import {
    MODEL_CATALOG_REFRESH_TIMEOUT_MS,
    formatCatalogRefreshStatus,
    formatCatalogRefreshTimeoutStatus,
    isCatalogProbeRefreshRunning,
    mergeModelCatalog,
    runOrJoinCatalogProbeRefresh,
    subscribeCatalogProbeRefresh,
} from './settings_catalog.js';
import { setInlineStatus } from './ui_helpers.js';
import { parseModelSource } from './route_editor_primitives.js';
import { bindPopoverPosition } from './ui_interactions.js';

let sequence = 0;
const same = (a, b) => !!a && !!b && ['model', 'use_local', 'credential_profile_id'].every(key => a[key] === b[key]);
const node = (doc, tag, cls = '', text = '') => { const el = doc.createElement(tag); el.className = cls; el.textContent = text; return el; };
export const primaryModelLabel = value => value ? `${parseModelSource(value.model).model || value.model}${value.use_local ? ' · Local' : ''}` : 'Model not read';

export function createRoomModel({
    projectId = '', doc = document, onSaved = () => {}, onRead = () => {}, onCancel = () => {},
    onCatalogRefreshed = () => {}, catalogRefreshTimeoutMs = MODEL_CATALOG_REFRESH_TIMEOUT_MS,
} = {}) {
    const root = node(doc, 'section', 'room-model-editor');
    const saved = node(doc, 'p', 'ui-field-help'), status = node(doc, 'p', 'ui-field-help'); status.setAttribute('role', 'status');
    const capsLine = node(doc, 'p', 'ui-field-help room-model-capabilities'); capsLine.dataset.roomModelCapabilities = ''; capsLine.hidden = true;
    const host = node(doc, 'div', 'model-role-editor'); host.id = `room-model-${++sequence}`;
    const actions = node(doc, 'div', 'pm-content-actions');
    const make = (text, run) => { const b = node(doc, 'button', 'btn btn-default', text); b.type = 'button'; b.addEventListener('click', run); return b; };
    let stored = null, base = null, editor = null, dirty = false, dead = false, pending = null, blocked = false;
    let loadSequence = 0, editorSettings = null, editorCatalog = null, primaryCapabilities = null, updatingCatalog = false;
    let observingCatalogRefresh = isCatalogProbeRefreshRunning(), lastAppliedRefreshSeq = 0;
    const abort = new AbortController();
    const read = (url, init = {}, timeoutMs = 30000) => fetchJson(url, {
        cache: 'no-store', ...init, signal: AbortSignal.any([abort.signal, AbortSignal.timeout(timeoutMs)]),
    });
    const draft = () => {
        const values = editor?.collect() || {};
        return { model: values.OUROBOROS_MODEL || '', use_local: !!values.USE_LOCAL_MAIN,
            credential_profile_id: values.USE_LOCAL_MAIN ? '' : values[MODEL_ACCOUNTS_KEY]?.main || '' };
    };
    function findCatalogItem(modelStr, accountId = '') {
        const items = Array.isArray(editorCatalog?.items) ? editorCatalog.items : [];
        if (!modelStr || !items.length) return null;
        const parsed = parseModelSource(modelStr);
        return items.find((item) => {
            const matchModel = item.value === modelStr
                || (parseModelSource(item.value || item.id).source === parsed.source && (item.id === parsed.model || parseModelSource(item.value || item.id).model === parsed.model));
            return matchModel && (!accountId || item.credential_profile_id === accountId);
        }) || null;
    }
    function paintCapabilities() {
        const current = editor ? draft() : stored;
        const modelStr = String(current?.model || '').trim();
        if (!modelStr || current?.use_local) { capsLine.textContent = ''; capsLine.hidden = true; return; }
        const item = findCatalogItem(modelStr, current?.credential_profile_id || '');
        const caps = item || (stored && modelStr === stored.model ? primaryCapabilities : null);
        let summary = modelCapabilitiesLine(caps);
        const src = String(caps?.capability_source || '');
        const isFoundry = src.includes('foundry') || /(?:^|@)azure/i.test(modelStr) || /foundry/i.test(String(item?.provider_label || item?.source || ''));
        if (isFoundry && caps && !Array.isArray(caps.reasoning_efforts)) {
            summary = summary ? `${summary} · Thinking: Not probed yet` : 'Not probed yet';
        } else if (isFoundry && !caps) {
            summary = 'Not probed yet';
        }
        capsLine.textContent = summary;
        capsLine.hidden = !summary;
    }
    function paint() {
        saved.textContent = `Saved primary: ${primaryModelLabel(stored)}`;
        host.inert = !!pending;
        apply.disabled = !editor || !stored || !!pending || blocked || !dirty || !draft().model;
        check.disabled = !!pending || updatingCatalog; apply.textContent = pending ? 'Applying…' : 'Apply';
        updateCatalog.disabled = !!pending || updatingCatalog;
        updateCatalog.textContent = updatingCatalog
            ? 'Updating catalog…'
            : (observingCatalogRefresh ? 'Join catalog update' : 'Update catalog');
        paintCapabilities();
    }
    function sync(value, capabilities) {
        if (dead) return;
        if (capabilities !== undefined) {
            primaryCapabilities = capabilities && typeof capabilities === 'object' ? capabilities : null;
        }
        if (!value) { paint(); return; }
        stored = { ...value };
        if (!dirty && !pending) {
            base = { ...value };
            if (editor && editorSettings && !same(draft(), stored)) renderEditor();
        }
        paint();
    }
    function renderEditor() {
        editor?.destroy();
        editor = createModelRolesEditor({ hostId: host.id, doc: () => doc, showContext: false, browseModels: true,
            onChange() { ++loadSequence; dirty = true; status.textContent = 'Unsaved choice'; paint(); } });
        editor.load({ ...editorSettings, OUROBOROS_MODEL: stored.model, USE_LOCAL_MAIN: stored.use_local,
            [MODEL_ACCOUNTS_KEY]: { main: stored.credential_profile_id } },
        { providerProfiles: editorSettings?._meta?.setup_contract?.providerProfiles || {}, modelSlots: [
            { slot: 'main', settingKey: 'OUROBOROS_MODEL', inputId: `${host.id}-input`, settingsToggleId: `${host.id}-local`, label: 'Primary model' },
        ] });
        editor.mount();
        if (editorCatalog) editor.adoptCatalog(editorCatalog);
    }
    async function load({ editorRequired = true } = {}) {
        if (pending) return pending;
        const request = ++loadSequence;
        status.textContent = 'Reading primary model…';
        try {
            const reply = await apiClient.roomPrimaryModel(projectId, abort.signal);
            if (dead || request !== loadSequence) return;
            if (reply.project_id !== projectId || !reply.primary_model) throw Error('Model response belongs to another room or is incomplete.');
            sync(reply.primary_model);
            onRead(reply.primary_model);
            blocked = false;
            if (!editorRequired) { status.textContent = ''; paint(); return; }
            if (dirty) { base = { ...stored }; status.textContent = 'Current model checked. Your draft is kept; Apply compares this version.'; paint(); return; }
            const settings = await read('/api/settings');
            if (dead || request !== loadSequence) return;
            const settingsChanged = JSON.stringify(editorSettings) !== JSON.stringify(settings);
            editorSettings = settings;
            // Reopening an unchanged editor must not replace a field under a
            // keyboard gesture or reset its Search toggle while reads finish.
            if (!dirty && (!editor || settingsChanged)) renderEditor();
            status.textContent = dirty ? 'Your draft is kept.' : ''; paint();
            try { const catalog = await read('/api/model-catalog'); if (!dead && request === loadSequence) { editorCatalog = catalog; editor.adoptCatalog(catalog); paintCapabilities(); } }
            catch (error) { if (!dead) status.textContent = `Suggestions unavailable: ${error.message}. Your saved selection is kept.`; }
        } catch (error) { if (!dead && request === loadSequence) { status.textContent = `Could not read the room model: ${error.message}`; paint(); } }
    }
    const apply = make('Apply', () => {
        if (apply.disabled) return;
        const problem = editor.validate();
        if (problem) { editor.noteSaveAttempt(); status.textContent = problem; return; }
        const desired = draft();
        ++loadSequence; // no earlier read may replace this write's authoritative readback
        blocked = false;
        pending = (async () => {
            try {
                const reply = await apiClient.ownerPrimaryModel({ project_id: projectId, primary_model: desired, expected_primary_model: base });
                if (dead) return false;
                if (reply.project_id !== projectId || !same(reply.primary_model, desired)) throw Error('Save response did not confirm this room and choice.');
                stored = { ...reply.primary_model }; base = { ...stored }; dirty = false;
                status.textContent = 'Primary saved. A following primary changes between calls; an in-flight call finishes unchanged.';
                onSaved(stored); return true;
            } catch (error) {
                if (!dead) { blocked = true; status.textContent = `Save not confirmed: ${error.message}. Your draft is kept. Check current model before applying again.`; }
                return false;
            } finally { pending = null; if (!dead) paint(); }
        })();
        paint();
    });
    apply.className = 'btn btn-primary'; apply.dataset.roomModelApply = '';
    const check = make('Check current model', () => void load()); check.dataset.roomModelCheck = '';
    function applyRefreshedCatalog(data, seq = 0) {
        if (dead || !data) return;
        if (seq && seq === lastAppliedRefreshSeq) return;
        if (seq) lastAppliedRefreshSeq = seq;
        editorCatalog = mergeModelCatalog(editorCatalog || {}, data);
        editor?.adoptCatalog(data);
        const matched = stored?.model ? findCatalogItem(stored.model, stored.credential_profile_id || '') : null;
        if (matched) primaryCapabilities = matched;
        const { text, tone } = formatCatalogRefreshStatus(data, { probe: true });
        setInlineStatus(status, text, tone);
        onCatalogRefreshed(data);
        paint();
    }
    const unsubscribeCatalogRefresh = subscribeCatalogProbeRefresh((event) => {
        if (dead) return;
        if (event.state === 'running') {
            observingCatalogRefresh = true;
            if (!updatingCatalog && !pending && !dirty) {
                setInlineStatus(status, 'Model catalog refresh is running…', 'muted');
            }
            paint();
            return;
        }
        observingCatalogRefresh = false;
        if (event.state === 'done') {
            applyRefreshedCatalog(event.data, event.seq);
            return;
        }
        if (event.state === 'error') {
            if (event.seq && event.seq === lastAppliedRefreshSeq) return;
            if (event.seq) lastAppliedRefreshSeq = event.seq;
            setInlineStatus(status, `Catalog update failed: ${event.message}`, 'warn');
            paint();
        }
    });
    async function refreshCatalogOnDemand() {
        if (updatingCatalog || pending || dead) return;
        const joining = isCatalogProbeRefreshRunning();
        updatingCatalog = true;
        setInlineStatus(
            status,
            joining ? 'Rejoining in-flight model catalog refresh…' : 'Updating model catalog & probing thinking levels…',
            'muted',
        );
        paint();
        try {
            const outcome = await runOrJoinCatalogProbeRefresh({
                timeoutMs: catalogRefreshTimeoutMs,
                signal: abort.signal,
            });
            if (dead || outcome.status === 'aborted') return;
            if (outcome.status === 'ok') {
                observingCatalogRefresh = false;
                applyRefreshedCatalog(outcome.data, outcome.seq);
                return;
            }
            if (outcome.status === 'unconfirmed') {
                observingCatalogRefresh = isCatalogProbeRefreshRunning();
                const { text, tone } = formatCatalogRefreshTimeoutStatus(outcome.timeout_ms);
                setInlineStatus(status, text, tone);
                return;
            }
            observingCatalogRefresh = false;
            if (outcome.seq) lastAppliedRefreshSeq = outcome.seq;
            setInlineStatus(status, `Catalog update failed: ${outcome.error?.message || outcome.error}`, 'warn');
        } finally {
            updatingCatalog = false;
            if (!dead) paint();
        }
    }
    const updateCatalog = make('Update catalog', () => void refreshCatalogOnDemand());
    updateCatalog.dataset.roomModelUpdateCatalog = '';
    function cancelDraft() { if (!pending && !blocked) { dirty = false; base = stored && { ...stored }; if (editorSettings && editor) renderEditor(); status.textContent = ''; paint(); } }
    const cancel = make('Cancel', () => { if (!pending) { cancelDraft(); onCancel(); } });
    actions.append(apply, check, updateCatalog, cancel);
    root.append(saved, host, capsLine, node(doc, 'p', 'ui-field-help', projectId
        ? 'This project’s following primary changes between calls; in-flight calls finish unchanged. Helpers, reviewers and Safety keep their own routes. Availability is checked when a call starts.'
        : 'Main’s global primary and its inherited defaults. Project selections stay independent. Changes apply between calls; dispatched calls finish unchanged.'), actions, status);
    paint();
    return { root, load, sync, cancelDraft, hasPendingSave: () => !!pending || blocked,
        pendingSave: () => pending || Promise.resolve(!blocked),
        destroy() { dead = true; ++loadSequence; abort.abort(); unsubscribeCatalogRefresh(); editor?.destroy(); } };
}

/** A selectable current-model capsule; its larger source/model editor floats above, never lifts the message field. */
export function createComposerModel({ el, row, projectId, onSaved, doc = document }) {
    el.classList.add('chat-capsule', 'chat-model-mode'); el.dataset.known = 'false';
    const head = node(doc, 'button', 'chat-capsule-head ui-hit-area'); head.type = 'button'; head.setAttribute('aria-expanded', 'false');
    const value = node(doc, 'span', 'chat-capsule-value', 'Not read'); value.dataset.i18nAuthored = '';
    head.append(value); el.append(head);
    let opened = false, position = null, last = null, dead = false;
    const panel = node(doc, 'div', 'ui-popup room-model-popup'); panel.hidden = true;
    const model = createRoomModel({ projectId, doc, onRead: sync, onCancel() { close(false); head.focus({ preventScroll: true }); }, onSaved(next) { sync(next); onSaved?.(); }, onCatalogRefreshed() { onSaved?.(); } }); panel.append(model.root);
    const capsule = { el, kind: 'model', peers: [], isOpen: () => opened, isSettled: () => true,
        snapClosed: close, measureName() {}, relayout() { position?.reposition(); }, sayHint() {} };
    function close(discard = true) { if (opened && discard && !model.hasPendingSave()) model.cancelDraft(); opened = false; el.dataset.open = 'false'; panel.hidden = true; position?.destroy(); position = null; head.setAttribute('aria-expanded', 'false'); }
    function sync(next, caps) { if (!next || dead) return; last = next; value.textContent = parseModelSource(next.model).model || next.model; head.setAttribute('aria-label', `Primary model: ${value.textContent}. Change model`); el.dataset.known = 'true'; model.sync(next, caps); }
    async function open() {
        capsule.peers.forEach(peer => peer.snapClosed()); opened = true; el.dataset.open = 'true';
        if (!panel.isConnected) doc.body.append(panel);
        panel.hidden = false; head.setAttribute('aria-expanded', 'true'); position = bindPopoverPosition(panel, { anchor: head });
        await model.load(); if (opened && !dead) { position?.reposition(); panel.querySelector('[data-model-role-model]')?.focus(); }
    }
    const click = () => opened ? close() : void open();
    const outside = event => { if (!el.contains(event.target) && !panel.contains(event.target) && !event.target.closest?.('.ui-model-options')) close(); };
    const key = event => { if (opened && event.key === 'Escape') { event.preventDefault(); close(); head.focus({ preventScroll: true }); } };
    head.addEventListener('click', click); doc.addEventListener('pointerdown', outside); doc.addEventListener('keydown', key);
    // Initial read is scoped, independent of bounded sidebar presence.
    void model.load({ editorRequired: false });
    return { capsule, syncState(data) {
            const caps = data && 'primary_model_capabilities' in data ? data.primary_model_capabilities : (data?.primary_model ? null : undefined);
            sync(data?.primary_model || last, caps);
        }, hasPendingSave: model.hasPendingSave, pendingSave: model.pendingSave,
        destroy() { dead = true; close(false); model.destroy(); panel.remove(); head.removeEventListener('click', click); doc.removeEventListener('pointerdown', outside); doc.removeEventListener('keydown', key); } };
}
