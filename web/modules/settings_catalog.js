import { accountRows, claudexorStatus, READ_OK } from './claudexor_status_store.js';
import { apiFetch } from './api_client.js';
import { setInlineStatus } from './ui_helpers.js';
export const MODEL_CATALOG_TIMEOUT_MS = 25000;
export const MODEL_CATALOG_REFRESH_TIMEOUT_MS = 60000;
let catalogRefreshSeq = 0;
const buttonRefreshes = new WeakMap();
let activeProbeRefresh = null;
const probeRefreshListeners = new Set();

// Account login/status is the authority for subscription model discovery. Keep
// one small signature of the confirmed account facts so a newly settled login
// (or a changed account) can refresh the existing catalog without polling or
// replacing the owner's in-memory model draft.
export function accountCatalogRefreshKey(view) {
    if (view?.reads?.accounts !== READ_OK) return null;
    return JSON.stringify(accountRows(view.snapshot || {}).map((row) => ({
        harness: row.harness,
        profile_id: row.profile_id,
        display_name: row.display_name,
        enabled: row.enabled,
        identity: {
            email: row.identity?.email || '',
            plan: row.identity?.plan || '',
        },
        verification: row.status?.verification || '',
        availability: row.status?.availability || '',
    })));
}

/** Own the Accounts subscription beside catalog refresh; never reload Settings. */
export function watchAccountModelCatalog() {
    let ready = false;
    let lastKey = null;
    const dispose = claudexorStatus.subscribe((view) => {
        const next = accountCatalogRefreshKey(view);
        if (!ready || next === null) {
            // An unread/failed facet resets confirmation, so reconnect refreshes
            // even unchanged accounts; an identical settled poll stays quiet.
            lastKey = next;
            return;
        }
        if (next === lastKey) return;
        lastKey = next;
        void refreshModelCatalog();
    });
    return {
        arm() {
            lastKey = accountCatalogRefreshKey(claudexorStatus);
            ready = true;
        },
        dispose,
    };
}

/**
 * Read provenance belongs to discovery, never to the owner's saved assignment.
 * One unreachable source among several is `partial`: the catalogs that did
 * answer are real, and claiming the whole read failed hid working API models.
 */
export function catalogReadState(data = {}) {
    if (data.read_state) return data.read_state;
    if (data.stale || data.freshness === 'stale') return 'stale';
    if (data.error || data.errors?.length) {
        return Array.isArray(data.items) && data.items.length ? 'partial' : 'failed';
    }
    if (data.partial) return 'partial';
    return Array.isArray(data.items) ? 'ok' : 'not_read';
}

/** Enrich the existing editor state; a read gap cannot erase last-known choices. */
export function mergeModelCatalog(previous = {}, incoming = {}) {
    const read_state = catalogReadState(incoming);
    const retain = read_state !== 'ok';
    const merge = (key, identity) => {
        const before = Array.isArray(previous[key]) ? previous[key] : [];
        if (!Array.isArray(incoming[key])) return before;
        if (!retain) return incoming[key];
        const retained = key === 'items' ? before.flatMap((item) => {
            const account = (incoming.account_catalogs || []).filter((envelope) => !item.source_id || item.source_id === envelope.source)
                .flatMap((envelope) => envelope.accounts || []).find((entry) => entry.credentialProfileId === item.credential_profile_id);
            return account?.catalog ? [] : [{ ...item, ...(account ? { availability: account.availability, problem: account.problem } : {}) }];
        }) : before;
        const entries = new Map(retained.map((item) => [identity(item), item]));
        for (const item of incoming[key]) entries.set(identity(item), item);
        return [...entries.values()];
    };
    return { ...(retain ? previous : {}), ...incoming, read_state,
        sources_read_state: Array.isArray(incoming.model_sources) ? read_state : (read_state === 'ok' ? 'not_read' : read_state),
        errors: incoming.errors || (incoming.error ? [{ error: incoming.error }] : []),
        items: merge('items', (item) => JSON.stringify([item.value || item.id, item.credential_profile_id || ''])),
        decision_models: merge('decision_models', (item) => String(item.value || item.id)),
        model_sources: merge('model_sources', (source) => source.id),
    };
}

/** Keep last-known native choices only for account reads that did not succeed. */
export function mergeHarnessModelCatalog(previous, current) {
    return { ...current, models: mergeModelCatalog({ items: previous?.models || [] }, {
        items: current.models || [], partial: current.model_catalog?.partial,
        account_catalogs: current.model_catalog ? [current.model_catalog] : [],
        errors: current.models_error ? [{ error: current.models_error }] : [],
    }).items };
}

const READ_ERROR_CAUSE_MAX = 160;
const READ_ERROR_NAMES_MAX = 3;

/**
 * One clause per cause, with the profiles that hit it named in front: nine
 * accounts sharing one quota limit is one fact, not nine. Every distinct cause
 * survives; repeated subjects collapse, names past three become a count, and a
 * cause past 160 characters is clamped with a visible ellipsis. httpx appends a
 * documentation pointer to every status error; the owner needs the status, not
 * the link. The vendor owns the message text, so its length is bounded here
 * rather than trusted.
 */
export function summarizeReadErrors(errors = []) {
    const groups = new Map();
    const seen = new Set();
    for (const error of errors) {
        const text = String(error?.error || error?.code || error?.provider_id || '')
            .split(/\s*For more information check:/)[0].trim().replace(/[.;,\s]+$/, '');
        const cause = text.length > READ_ERROR_CAUSE_MAX
            ? `${text.slice(0, READ_ERROR_CAUSE_MAX - 1)}…` : text;
        const subject = String(error?.credential_profile_id || '').trim();
        const identity = `${subject}\u0000${cause}`;
        if (seen.has(identity)) continue;
        seen.add(identity);
        if (!groups.has(cause)) groups.set(cause, []);
        if (subject) groups.get(cause).push(subject);
    }
    return [...groups].map(([cause, subjects]) => {
        if (!subjects.length) return cause;
        const names = subjects.length > READ_ERROR_NAMES_MAX
            ? `${subjects.slice(0, READ_ERROR_NAMES_MAX).join(', ')} and ${subjects.length - READ_ERROR_NAMES_MAX} more`
            : subjects.join(', ');
        return cause ? `${names}: ${cause}` : names;
    }).filter(Boolean).join('; ');
}

/**
 * Name what actually happened: which read failed, and what is usable anyway.
 * Read failures are stated one clause per cause, with the profiles named per
 * cause, so a shared vendor limit reads as one sentence instead of a list.
 * `compact` is the per-row form under a section banner that already lists the
 * failed reads: one short sentence, never the error list repeated per row.
 */
export function catalogReadNote(data = {}, { compact = false } = {}) {
    const state = catalogReadState(data);
    if (state === 'ok') return '';
    if (compact) {
        const short = state === 'partial' ? 'Some model sources could not be read.'
            : state === 'stale' ? 'Model catalog is last known.'
                : ['failed', 'transport'].includes(state) ? 'Model catalog could not be read.'
                    : 'Model catalog has not been read yet.';
        return `${short} Existing suggestions and your selection are kept.`;
    }
    const errors = data.errors || [];
    const clauses = summarizeReadErrors(errors);
    const loaded = (Array.isArray(data.items) ? data.items : []).filter(
        (item) => !String(item?.value || item?.id || '').startsWith('claudexor::')).length;
    const reason = state === 'partial' && errors.length
        ? `Some model sources could not be read: ${clauses}.${loaded
            ? ` ${loaded} API model${loaded === 1 ? '' : 's'} loaded.` : ''}`
        : errors.length ? `Model catalog could not be read: ${clauses}.`
            : state === 'stale' ? 'Model catalog is last known.' : state === 'partial' ? 'Some account model lists could not be read.'
                : ['failed', 'transport'].includes(state) ? 'Model catalog could not be read.' : 'Model catalog has not been read yet.';
    return `${reason} Existing suggestions and your selection are kept. Refresh Model Catalog in Models to retry.`;
}

export function formatCatalogRefreshStatus(data = {}, { probe = false } = {}) {
    const items = Array.isArray(data?.items) ? data.items : [];
    const read_state = catalogReadState(data);
    const summary = probe && data?.refresh_summary && typeof data.refresh_summary === 'object'
        ? data.refresh_summary : null;

    if (summary) {
        const confirmed = Number(summary.probed_confirmed ?? summary.probed ?? 0);
        const failed = Number(summary.probed_failed ?? 0);
        const summaryErrors = Array.isArray(summary.errors)
            ? summary.errors.map((e) => (typeof e === 'string' ? { error: e } : e)).filter(Boolean)
            : (summary.error ? [{ error: String(summary.error) }] : []);
        const refreshFailed = summary.ok === false || summary.saved === false || summaryErrors.length > 0 || failed > 0;
        if (refreshFailed) {
            const parts = [];
            if (summary.saved === false) parts.push('Catalog refresh could not be saved');
            else if (summary.ok === false) parts.push('Catalog refresh failed');
            else parts.push('Catalog refresh partially completed');

            const probeStats = [];
            if (confirmed > 0) probeStats.push(`${confirmed} confirmed`);
            if (failed > 0) probeStats.push(`${failed} failed`);
            if (probeStats.length) parts.push(`probes: ${probeStats.join(', ')}`);

            const cause = summarizeReadErrors(summaryErrors);
            if (cause) parts.push(cause);

            const readNote = read_state !== 'ok' ? catalogReadNote({ ...data, read_state }, { compact: true }) : '';
            const kept = items.length ? `${items.length} model${items.length === 1 ? '' : 's'} kept.` : '';
            return { text: [`${parts.join(' — ')}.`, kept, readNote].filter(Boolean).join(' '), tone: 'warn' };
        }
    }

    if (read_state !== 'ok') {
        return { text: catalogReadNote({ ...data, read_state }), tone: 'warn' };
    }
    if (items.length) {
        if (probe) {
            const confirmed = Number(summary?.probed_confirmed ?? summary?.probed ?? 0);
            return {
                text: `Updated catalog: ${items.length} models${confirmed > 0 ? ` (${confirmed} probed)` : ''}.`,
                tone: 'ok',
            };
        }
        return { text: `Loaded ${items.length} models.`, tone: 'ok' };
    }
    return { text: 'No provider catalogs available yet. This is optional.', tone: 'muted' };
}

export function formatCatalogRefreshTimeoutStatus(timeoutMs = MODEL_CATALOG_REFRESH_TIMEOUT_MS) {
    const seconds = Math.max(1, Math.round(Number(timeoutMs || MODEL_CATALOG_REFRESH_TIMEOUT_MS) / 1000));
    return {
        text: `Catalog refresh is still running after ${seconds}s (outcome unconfirmed). Existing suggestions are kept; press again to rejoin or wait for completion.`,
        tone: 'warn',
    };
}

export function isCatalogProbeRefreshRunning() {
    return Boolean(activeProbeRefresh);
}

export function subscribeCatalogProbeRefresh(listener) {
    if (typeof listener !== 'function') return () => {};
    probeRefreshListeners.add(listener);
    return () => { probeRefreshListeners.delete(listener); };
}

function notifyProbeRefresh(event) {
    for (const listener of [...probeRefreshListeners]) {
        try { listener(event); } catch { /* listener errors must not break sibling observers */ }
    }
}

function setCatalogStatus(statusEl, text, tone = 'muted') {
    setInlineStatus(statusEl, text, tone);
}

function broadcastCatalog(data) {
    if (typeof document === 'undefined' || typeof document.dispatchEvent !== 'function' || typeof CustomEvent !== 'function') return;
    document.dispatchEvent(new CustomEvent('settings-model-catalog:updated', {
        detail: data,
    }));
}

function fillCatalogDatalist(data) {
    const list = typeof document !== 'undefined' ? document.getElementById?.('settings-model-catalog') : null;
    if (list) {
        const { items } = mergeModelCatalog({ items: [...list.options].map((option) => ({ value: option.value, label: option.label })) }, data);
        list.innerHTML = '';
        for (const item of items) {
            const option = document.createElement('option');
            option.value = item.value || item.id || '';
            option.label = item.label || item.provider || '';
            list.appendChild(option);
        }
    }
    broadcastCatalog(data);
}

function ensureActiveProbeRefresh() {
    if (activeProbeRefresh) {
        return { entry: activeProbeRefresh, joined: true };
    }
    const refreshSeq = ++catalogRefreshSeq;
    const entry = { seq: refreshSeq, promise: null };
    entry.promise = (async () => {
        const resp = await apiFetch('/api/model-catalog/refresh', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ probe_thinking: true }),
            cache: 'no-store',
        });
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
        if (!Array.isArray(data?.items)) throw new Error(data?.error || 'Model catalog response has no model list');

        const items = Array.isArray(data.items) ? data.items : [];
        const errors = Array.isArray(data.errors) ? data.errors : [];
        const read_state = catalogReadState(data);
        const result = { ...data, items, errors, read_state };
        catalogRefreshSeq += 1;
        fillCatalogDatalist(result);
        const statusEl = typeof document !== 'undefined' ? document.getElementById?.('settings-model-catalog-status') : null;
        if (statusEl) {
            const { text, tone } = formatCatalogRefreshStatus(result, { probe: true });
            setCatalogStatus(statusEl, text, tone);
        }
        return result;
    })();
    activeProbeRefresh = entry;
    notifyProbeRefresh({ state: 'running', seq: refreshSeq });
    entry.promise.then(
        (data) => {
            if (activeProbeRefresh === entry) activeProbeRefresh = null;
            notifyProbeRefresh({ state: 'done', seq: refreshSeq, data });
        },
        (err) => {
            if (activeProbeRefresh === entry) activeProbeRefresh = null;
            const message = String(err?.message || err || 'unknown error');
            fillCatalogDatalist({ read_state: 'transport', errors: [{ provider_id: 'catalog', error: message }] });
            const statusEl = typeof document !== 'undefined' ? document.getElementById?.('settings-model-catalog-status') : null;
            if (statusEl) {
                setCatalogStatus(statusEl, `Model catalog failed: ${message}. This is optional.`, 'warn');
            }
            notifyProbeRefresh({ state: 'error', seq: refreshSeq, error: err, message });
        },
    );
    return { entry, joined: false };
}

/**
 * Start or rejoin the single in-flight probe refresh (`POST /api/model-catalog/refresh`).
 * Exceeding `timeoutMs` stops this caller's wait and reports the outcome as unconfirmed
 * without aborting the running server refresh, so either control can observe or rejoin it.
 */
export async function runOrJoinCatalogProbeRefresh({ timeoutMs = MODEL_CATALOG_REFRESH_TIMEOUT_MS, signal = null } = {}) {
    const { entry, joined } = ensureActiveProbeRefresh();
    let timeoutId = 0;
    let onAbort = null;
    const waiters = [
        entry.promise.then(
            (data) => ({ status: 'ok', data, joined, seq: entry.seq }),
            (error) => ({ status: 'error', error, joined, seq: entry.seq }),
        ),
    ];
    if (Number.isFinite(timeoutMs) && timeoutMs > 0) {
        waiters.push(new Promise((resolve) => {
            timeoutId = setTimeout(() => resolve({
                status: 'unconfirmed',
                unconfirmed: true,
                in_flight: activeProbeRefresh === entry,
                joined,
                timeout_ms: timeoutMs,
                seq: entry.seq,
            }), timeoutMs);
        }));
    }
    if (signal) {
        if (signal.aborted) {
            if (timeoutId) clearTimeout(timeoutId);
            return { status: 'aborted', in_flight: activeProbeRefresh === entry, joined, seq: entry.seq };
        }
        waiters.push(new Promise((resolve) => {
            onAbort = () => resolve({ status: 'aborted', in_flight: activeProbeRefresh === entry, joined, seq: entry.seq });
            signal.addEventListener('abort', onAbort, { once: true });
        }));
    }
    try {
        return await Promise.race(waiters);
    } finally {
        if (timeoutId) clearTimeout(timeoutId);
        if (signal && onAbort) signal.removeEventListener('abort', onAbort);
    }
}

export async function refreshModelCatalog({ button } = {}) {
    const options = arguments[0] && typeof arguments[0] === 'object' ? arguments[0] : {};
    const probe = Boolean(options.probe);
    const refreshSeq = ++catalogRefreshSeq;
    const statusEl = typeof document !== 'undefined' ? document.getElementById?.('settings-model-catalog-status') : null;
    const timeoutMs = Number.isFinite(options.timeoutMs) && options.timeoutMs > 0
        ? options.timeoutMs
        : (probe ? MODEL_CATALOG_REFRESH_TIMEOUT_MS : MODEL_CATALOG_TIMEOUT_MS);
    const joining = probe && isCatalogProbeRefreshRunning();
    setCatalogStatus(
        statusEl,
        probe
            ? (joining ? 'Rejoining in-flight model catalog refresh...' : 'Updating model catalog & probing thinking levels...')
            : 'Refreshing model catalog...',
        'muted',
    );
    if (button) {
        buttonRefreshes.set(button, refreshSeq);
        button.disabled = true;
        button.setAttribute('aria-busy', 'true');
    }

    if (probe) {
        try {
            const outcome = await runOrJoinCatalogProbeRefresh({ timeoutMs });
            if (outcome.status === 'ok') {
                return outcome.data;
            }
            if (outcome.status === 'unconfirmed') {
                const { text, tone } = formatCatalogRefreshTimeoutStatus(outcome.timeout_ms);
                setCatalogStatus(statusEl, text, tone);
                return { items: [], errors: [], unconfirmed: true, in_flight: true, timeout_ms: outcome.timeout_ms };
            }
            const message = String(outcome.error?.message || outcome.error || 'unknown error');
            return { items: [], errors: [{ provider_id: 'catalog', error: message }] };
        } finally {
            // Global freshness governs data, not a particular button's busy lease.
            if (button && buttonRefreshes.get(button) === refreshSeq) {
                buttonRefreshes.delete(button);
                button.disabled = false;
                button.removeAttribute('aria-busy');
            }
        }
    }

    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), timeoutMs);

    try {
        const resp = await apiFetch('/api/model-catalog', {
            cache: 'no-store',
            signal: controller.signal,
        });
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
        if (!Array.isArray(data?.items)) throw new Error(data?.error || 'Model catalog response has no model list');

        const items = Array.isArray(data.items) ? data.items : [];
        const errors = Array.isArray(data.errors) ? data.errors : [];
        if (refreshSeq !== catalogRefreshSeq) {
            return { items, errors, stale: true };
        }
        const read_state = catalogReadState(data);
        fillCatalogDatalist({ ...data, read_state });

        const { text, tone } = formatCatalogRefreshStatus({ ...data, read_state }, { probe: false });
        setCatalogStatus(statusEl, text, tone);
        return { ...data, items, errors, read_state };
    } catch (err) {
        if (refreshSeq !== catalogRefreshSeq) {
            return { items: [], errors: [{ provider_id: 'catalog', error: 'stale refresh' }], stale: true };
        }
        const message = err?.name === 'AbortError'
            ? `Timed out after ${Math.round(timeoutMs / 1000)}s`
            : (err.message || err);
        fillCatalogDatalist({ read_state: 'transport', errors: [{ provider_id: 'catalog', error: String(message) }] });
        setCatalogStatus(
            statusEl,
            `Model catalog failed: ${message}. This is optional.`,
            'warn',
        );
        return { items: [], errors: [{ provider_id: 'catalog', error: String(message) }] };
    } finally {
        clearTimeout(timeoutId);
        // Global freshness governs data, not a particular button's busy lease.
        if (button && buttonRefreshes.get(button) === refreshSeq) {
            buttonRefreshes.delete(button);
            button.disabled = false;
            button.removeAttribute('aria-busy');
        }
    }
}
