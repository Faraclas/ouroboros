// The shared Models editor for Settings and onboarding. Model strings remain
// the routing authority; account and context choices belong to the exact role.
// Catalog arrival only enriches choices. It never authors an assignment.
import { apiClient, fetchJson } from './api_client.js';
import { MODEL_CATALOG_TIMEOUT_MS, catalogReadNote, mergeModelCatalog } from './settings_catalog.js';
import { accountRows, bindStatusSurface, claudexorStatus } from './claudexor_status_store.js';
import { parseModelSource, composeModelSource, apiConnections, configuredApiProviders, indexProfilesByHarness,
    profileOptionsFor, routeChoiceGroups, selectHtml, mintStableId, unavailableConnectionState, API_CHOICE_PREFIX,
    DEFAULT_API_PROVIDER } from './route_editor_primitives.js';
import { PROCESSING_PREFERENCE_KEY, MODEL_PROCESSING_PREFERENCES_KEY, PROCESSING_CHOICES,
    processingSelectHtml, processingIntentLabel, processingCapabilityNote, catalogModelOptions } from './route_editor_primitives.js';
import { revealNewRow } from './ui_helpers.js';
import { escapeHtmlAttr as escapeHtml } from './utils.js';
import { modelChooserHtml, bindModelChoosers, updateModelChooser, setModelChooserSearch } from './model_chooser.js';
import { OWNER_TIERS, effortLabel, effortTier } from './effort_levels.js';

export const MODEL_ACCOUNTS_KEY = 'OUROBOROS_MODEL_ACCOUNTS';
export const MODEL_CONTEXT_KEY = 'OUROBOROS_MODEL_CONTEXT_WINDOWS';

export { parseModelSource, composeModelSource } from './route_editor_primitives.js';

export function modelRoleMap(value) {
    if (typeof value === 'string') {
        try { value = JSON.parse(value); } catch (_) { return {}; }
    }
    return value && typeof value === 'object' && !Array.isArray(value) ? { ...value } : {};
}

/**
 * The row's stored source spelling (`openrouter`, `openai`, `subscription:x`,
 * `inherit`) as the shared select vocabulary. Mapping happens only here and in
 * `sourceFromChoice`, so the stored model strings never learn a new spelling.
 */
export function sourceChoice(source) {
    const raw = String(source || '');
    if (!raw || raw === 'inherit' || raw.startsWith('subscription:')) return raw;
    return `${API_CHOICE_PREFIX}${raw}`;
}

export function sourceFromChoice(choice) {
    const raw = String(choice || '');
    return raw.startsWith(API_CHOICE_PREFIX)
        ? raw.slice(API_CHOICE_PREFIX.length) || DEFAULT_API_PROVIDER : raw;
}

/**
 * The Models source select. One vocabulary with Agents: the same groups, the
 * same order, the same configured-only API list; only the "Uses Main" entry and
 * the absent agent-session group are specific to a model role.
 * @param {{sources?: Array, providers?: Array<{id:string,label?:string}>, connections?: Array,
 *   current?: string, catalogKnown?: boolean, accountsKnown?: boolean, providerProfiles?: object}} args
 *   `providers` is `configuredApiProviders()` output, `connections` `apiConnections()` output,
 *   `current` a stored row source.
 */
export function modelSourceGroups({ sources = [], providers = [], connections = [], current = '', inheritLabel = 'Uses Main',
    catalogKnown = false, accountsKnown = false, providerProfiles = {}, hasConfiguredAccounts = false } = {}) {
    return [
        ...(current === 'inherit' ? [{ options: [{ value: 'inherit', label: inheritLabel }] }] : []),
        ...routeChoiceGroups({ modelSources: sources, providers, connections, providerProfiles,
            currentChoice: current === 'inherit' ? '' : sourceChoice(current),
            catalogKnown, accountsKnown, hasConfiguredAccounts, includeSessions: false }),
    ];
}

export function modelContextNote(preview) {
    return preview?.window?.text || 'Context limit not known for this route.';
}

export function formatTokenCount(tokens) {
    const n = Number(tokens || 0);
    if (!Number.isFinite(n) || n <= 0) return '';
    if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2).replace(/\.?0+$/, '')}M`;
    if (n >= 1_000) return `${Math.round(n / 1_000)}K`;
    return String(Math.round(n));
}

export function formatReasoningEfforts(efforts, { offSupported } = {}) {
    if (!Array.isArray(efforts) || !efforts.length) return '';
    const set = new Set(efforts.map(effortTier).filter(Boolean));
    if (offSupported === true) set.add('none');
    const ordered = OWNER_TIERS.filter((tier) => set.has(tier));
    if (!ordered.length) return efforts.map(effortLabel).join(', ');
    const first = OWNER_TIERS.indexOf(ordered[0]);
    const last = OWNER_TIERS.indexOf(ordered[ordered.length - 1]);
    if (ordered.length >= 2 && last - first + 1 === ordered.length) {
        return `${effortLabel(ordered[0])}–${effortLabel(ordered[ordered.length - 1])}`;
    }
    return ordered.map(effortLabel).join(', ');
}

export function modelCapabilitiesLine(item) {
    if (!item || typeof item !== 'object') return '';
    const parts = [];
    const input = Number(item.max_input_tokens || 0);
    const total = Number(item.context_window || item.max_context_window || 0);
    const output = Number(item.max_output_tokens || 0);
    if (input > 0 && total > 0 && input !== total) {
        parts.push(`Context: ${formatTokenCount(total)} (${formatTokenCount(input)} input)`);
    } else if (input > 0) {
        parts.push(`Context: ${formatTokenCount(input)} input`);
    } else if (total > 0) {
        parts.push(`Context: ${formatTokenCount(total)}`);
    }
    if (output > 0) parts.push(`Max output: ${formatTokenCount(output)}`);
    const thinking = formatReasoningEfforts(item.reasoning_efforts, { offSupported: item.reasoning_off_supported });
    if (thinking) parts.push(`Thinking: ${thinking}`);
    return parts.join(' · ');
}

export function contextTierPresets(item, preview) {
    const tiers = item?.pricing_tiers || preview?.window?.pricing_tiers || null;
    const rawReserve = Number(preview?.window?.reserve || 0);
    const reserve = Number.isSafeInteger(rawReserve) && rawReserve > 0 ? rawReserve : 0;
    const maxInput = Number(item?.max_input_tokens || preview?.window?.max_input_tokens || 0);
    const ctxWindow = Number(item?.context_window || item?.max_context_window || preview?.window?.context_window || 0);
    const fmt = (n) => Number(n).toLocaleString('en-US');
    const found = [];
    const seen = new Set();
    const add = (value, label, title) => {
        const n = Number(value || 0);
        if (!Number.isSafeInteger(n) || n <= 0 || seen.has(n)) return;
        seen.add(n);
        found.push({ value: n, label, title });
    };
    const maxSafeTotal = (Number.isSafeInteger(ctxWindow) && ctxWindow > 0)
        ? (reserve > 0 && Number.isSafeInteger(maxInput) && maxInput > 0
            ? Math.min(ctxWindow, maxInput + reserve)
            : ctxWindow)
        : 0;
    if (maxSafeTotal > 0) {
        const totalTitle = reserve > 0 && maxSafeTotal > reserve
            ? `Sets Window to ${fmt(maxSafeTotal)} total (${fmt(maxSafeTotal - reserve)} usable input + ${fmt(reserve)} reply reserve)`
            : `Sets Window to ${fmt(maxSafeTotal)} total`;
        const totalLabel = maxSafeTotal < ctxWindow
            ? `${formatTokenCount(maxSafeTotal - reserve)} input`
            : `${formatTokenCount(maxSafeTotal)} total`;
        add(maxSafeTotal, totalLabel, totalTitle);
    }
    if (reserve > 0) {
        const addInputPreset = (inputTokens) => {
            const inp = Number(inputTokens || 0);
            if (!Number.isSafeInteger(inp) || inp <= 0) return;
            const rawTotal = inp + reserve;
            const cap = maxSafeTotal > 0 ? maxSafeTotal : ctxWindow;
            const totalTokens = cap > 0 && rawTotal > cap ? cap : rawTotal;
            const usableInput = Math.max(0, totalTokens - reserve);
            add(
                totalTokens,
                `${formatTokenCount(usableInput)} input`,
                `Sets Window to ${fmt(totalTokens)} total (${fmt(usableInput)} usable input + ${fmt(reserve)} reply reserve)`,
            );
        };
        if (tiers && typeof tiers === 'object') {
            for (const tokens of Object.values(tiers)) addInputPreset(tokens);
        }
        if (maxInput > 0) addInputPreset(maxInput);
    }
    if (!found.length) return [];
    found.sort((a, b) => a.value - b.value);
    return [{ value: 0, label: 'Auto', title: 'Use automatic context window' }, ...found];
}

// The slot an empty role uses: Main, except the Safety Supervisor, which checks with the Light model (and so
// with Main when Light is empty too). A contract row may name its own (`inherits`); `none` means empty is Off.
const INHERITS = Object.freeze({ safety: 'light' });
export const inheritTargetOf = (slot) => String(slot?.inherits || INHERITS[slot?.slot] || 'main');
const isOffWhenEmpty = (slot) => inheritTargetOf(slot) === 'none';
const isDecisionSlot = (slot) => slot?.modality === 'decisions';

/**
 * The Settings-only Fast decision role (`OUROBOROS_MODEL_FAST_DECISION`). It is not a setup-contract row, so
 * onboarding never writes or clears it. Its picker lists only the catalog's `decision_models`; empty is Off.
 */
export const FAST_DECISION_SLOT = Object.freeze({
    slot: 'fast_decision', stateKey: 'fastDecisionModel', settingKey: 'OUROBOROS_MODEL_FAST_DECISION',
    inputId: 's-model-fast-decision', settingsInputId: 's-model-fast-decision', settingsToggleId: '',
    label: 'Fast decision', inherits: 'none', modality: 'decisions',
    note: 'Answers yes/no and choice questions quickly, with no written reasons. Only decision models are listed. Empty is Off; nothing uses it yet.',
});

export function modelRolesHost(id) {
    return `<div id="${escapeHtml(id)}" class="model-role-editor"></div>`;
}

/** In-memory form controller; refreshes have no settings or login side effects. */
export function createModelRolesEditor({ hostId, store = claudexorStatus,
    doc = () => document, onChange = () => {}, catalogFetch = fetchJson, showContext = true, browseModels = false } = {}) {
    const getDoc = typeof doc === 'function' ? doc : () => doc;
    let slots = [];
    let rows = [];
    let settings = {};
    let providerProfiles = {};
    let apiProviders = [];
    let connections = [];
    let catalog = { items: [], model_sources: [], read_state: 'not_read' };
    let loaded = false;
    let destroyed = false;
    let disposeStatus = null;
    let disposeChoosers = () => {};
    let validationAttempted = false;
    let processingPreference = '', processingTouched = false;
    const catalogs = new Map();
    const requests = new Map();
    const responseEdits = new WeakSet();
    const host = () => getDoc()?.getElementById(hostId);

    function rowState(slot, value, index = -1) {
        const account = modelRoleMap(settings[MODEL_ACCOUNTS_KEY])[slot.slot];
        const context = modelRoleMap(settings[MODEL_CONTEXT_KEY])[slot.slot];
        const processing = modelRoleMap(settings[MODEL_PROCESSING_PREFERENCES_KEY])[slot.slot];
        const parsed = parseModelSource(value);
        if (!parsed.model && !['main', 'fallback'].includes(slot.slot)) parsed.source = 'inherit';
        return { id: index < 0 ? slot.slot : mintStableId('fallback', rows.map((row) => row.id)), slot,
            ...parsed, account: String(index < 0 ? account || '' : account?.[index] || ''),
            context: index < 0 ? context || 0 : context?.[index] || 0,
            processing_preference: String(index < 0 ? processing || '' : processing?.[index] || ''),
            local: settings[`USE_LOCAL_${slot.slot.toUpperCase()}`] === true
                || settings[`USE_LOCAL_${slot.slot.toUpperCase()}`] === 'true' };
    }

    function collect() {
        if (!loaded) return {};
        const result = {};
        const accounts = modelRoleMap(settings[MODEL_ACCOUNTS_KEY]);
        const windows = modelRoleMap(settings[MODEL_CONTEXT_KEY]);
        const processing = modelRoleMap(settings[MODEL_PROCESSING_PREFERENCES_KEY]);
        for (const slot of slots) {
            const matching = rows.filter((row) => row.slot.slot === slot.slot);
            const fallback = slot.slot === 'fallback';
            const values = matching.map((row) => composeModelSource(row.source, row.model));
            result[slot.settingKey] = fallback ? values.join(', ') : values[0] || '';
            const pins = matching.map((row) => sourceId(row) ? row.account : '');
            const contexts = matching.map((row) => Number(row.context || 0));
            const preferences = matching.map((row) => row.processing_preference);
            if (pins.some(Boolean) || slot.slot in accounts) accounts[slot.slot] = fallback ? pins : pins[0] || '';
            if (contexts.some(Boolean) || slot.slot in windows) windows[slot.slot] = fallback ? contexts : contexts[0] || 0;
            if (preferences.some(Boolean) || slot.slot in processing) processing[slot.slot] = fallback ? preferences : preferences[0] || '';
            if (slot.settingsToggleId) result[`USE_LOCAL_${slot.slot.toUpperCase()}`] = matching[0]?.local || false;
        }
        if (Object.keys(accounts).length) result[MODEL_ACCOUNTS_KEY] = accounts;
        if (Object.keys(windows).length) result[MODEL_CONTEXT_KEY] = windows;
        // Wait pickers use showContext:false and author model/account only.
        if (showContext && Object.keys(processing).length) result[MODEL_PROCESSING_PREFERENCES_KEY] = processing;
        if (showContext && (processingTouched || PROCESSING_PREFERENCE_KEY in settings)) result[PROCESSING_PREFERENCE_KEY] = processingPreference;
        return result;
    }

    function changed(slot = '') { onChange(collect(), { slot }); }
    function rowErrors(row) {
        const errors = [];
        if (row.processing_preference && !PROCESSING_CHOICES.includes(row.processing_preference)) errors.push({ field: '[data-model-role-processing]', message: `${row.slot.label}: choose Standard, Fast, Economy or inherited processing.` });
        if (['main', 'fallback'].includes(row.slot.slot) && !row.model.trim()) {
            errors.push({ field: '[data-model-role-model]', message: `${row.slot.label}: choose a model${row.slot.slot === 'fallback' ? ' or remove this fallback' : ''}.` });
        }
        const contextInput = getDoc()?.getElementById(`${inputIdFor(row)}-context`);
        if (contextInput?.validity?.badInput || !Number.isSafeInteger(Number(row.context || 0)) || Number(row.context || 0) < 0) {
            errors.push({ field: '[data-model-role-context]', message: `${row.slot.label}: context window must be a positive whole number, or Auto.` });
        }
        return errors;
    }
    function validateAll() { return [
        ...(processingPreference && !PROCESSING_CHOICES.includes(processingPreference) ? ['Choose Standard, Fast, Economy or route defaults for Processing.'] : []),
        ...rows.flatMap((row) => rowErrors(row).map(({ message }) => message)),
    ]; }
    // The row an empty role resolves to, along its inherit chain (safety → light → main).
    function inheritedRow(row) {
        let current = row;
        for (let step = 0; step < 4 && current?.source === 'inherit'; step += 1) {
            if (isOffWhenEmpty(current.slot)) return undefined;
            const target = inheritTargetOf(current.slot);
            current = rows.find((entry) => entry.slot.slot === target && entry !== current)
                || rows.find((entry) => entry.slot.slot === 'main');
        }
        return current;
    }
    const inheritName = (row) => {
        if (isOffWhenEmpty(row.slot)) return 'Off';
        const target = slots.find((slot) => slot.slot === inheritTargetOf(row.slot));
        return String(target?.label || 'Main').replace(/ Model$/, '');
    };
    const emptyUsesText = (row) => (isOffWhenEmpty(row.slot) ? 'Off — choose a decision model'
        : inheritTargetOf(row.slot) === 'main' ? 'Empty uses Main' : `Empty uses the ${inheritName(row)} model`);
    const inheritLabel = (row) => (isOffWhenEmpty(row.slot) ? 'Off' : `Uses ${inheritName(row)}`);
    function effectiveSource(row) {
        if (row.source !== 'inherit') return row.source;
        if (isOffWhenEmpty(row.slot)) return parseModelSource(decisionItems()[0]?.value || '').source || 'openrouter';
        return inheritedRow(row)?.source || 'openrouter';
    }
    function responseModel(row) {
        const selected = row.source === 'inherit' ? inheritedRow(row) : row;
        return selected ? composeModelSource(selected.source, selected.model) : '';
    }
    function sourceId(row) { const source = effectiveSource(row); return source.startsWith('subscription:') ? source.slice(13) : ''; }
    function catalogKey(row) { return JSON.stringify([sourceId(row), row.account]); }
    const decisionItems = () => (Array.isArray(catalog.decision_models) ? catalog.decision_models : []);
    // A saved source whose key is gone stays selectable and labelled; discovery
    // only widens the list, it never rewrites the owner's assignment.
    function sourceGroupsFor(row, facts = {}) {
        let groups = modelSourceGroups({ sources: catalog.model_sources, providers: apiProviders, connections,
            providerProfiles, current: row.source, inheritLabel: inheritLabel(row), ...facts });
        if (isDecisionSlot(row.slot)) {
            // Only sources that list a decision model; the saved choice and Off stay identifiable.
            const serving = new Set(decisionItems().map((item) => sourceChoice(parseModelSource(item.value || item.id).source)));
            groups = groups.map((group) => ({ ...group, options: group.options.filter((option) => option.value === 'inherit'
                || option.value === sourceChoice(row.source) || serving.has(option.value)) }))
                .filter((group) => group.options.length);
        }
        if (!browseModels) return groups;
        const accounts = accountRows(store.snapshot || {});
        const active = option => option.value.startsWith(API_CHOICE_PREFIX)
            ? apiProviders.some(provider => sourceChoice(provider.id) === option.value)
            : catalog.model_sources.some(source => `subscription:${source.id}` === option.value
                && store.accountsKnown && accounts.some(account => account.harness === source.credentialHarness && account.enabled));
        // A saved unavailable route remains identifiable, never silently replaced.
        return groups.map(group => ({ ...group, options: group.options.filter(option => option.value
            && (active(option) || option.value === sourceChoice(row.source))).map(option => ({
                ...option, disabled: option.disabled || !active(option),
            })) })).filter(group => group.options.length);
    }
    // A saved API source that cannot send says why under its row; the select keeps it chosen.
    function keyNote(row) {
        if (row.local || !row.model || row.source === 'inherit' || sourceId(row)
            || apiProviders.some((provider) => provider.id === row.source)) return '';
        return { off: 'This key is turned off in Accounts; nothing is sent through it.',
            removed: 'This key was removed in Accounts; nothing is sent through it.',
            'no key': 'This source has no key in Accounts.' }[unavailableConnectionState(row.source, connections)];
    }
    function itemsFor(row) {
        if (isDecisionSlot(row.slot)) {
            // An Off row offers every decision model with its source; a chosen source narrows the list.
            return row.source === 'inherit' ? decisionItems()
                : decisionItems().filter((item) => parseModelSource(item.value || item.id).source === row.source);
        }
        return sourceId(row) ? (catalogs.get(catalogKey(row))?.items || [])
            : catalog.items.filter((item) => parseModelSource(item.value || item.id).source === row.source);
    }
    function currentItem(row) {
        const model = row.source === 'inherit' ? inheritedRow(row)?.model : row.model;
        const matches = itemsFor(row).filter((item) => (parseModelSource(item.value || item.id).model === model
            || item.id === model) && (!row.account || item.credential_profile_id === row.account));
        return matches.length === 1 ? matches[0] : undefined;
    }

    function inputIdFor(row) {
        return row.slot.slot === 'fallback' && rows.find((entry) => entry.slot === row.slot) !== row
            ? `${hostId}-${row.id}` : row.slot.inputId;
    }

    function detailsHtml(row) {
        // Context and response limits describe chat routes; a decision model answers typed questions only.
        if (!showContext || isDecisionSlot(row.slot)) return '';
        return `<details class="model-role-details"><summary>Context &amp; processing · <span data-processing-summary>${escapeHtml(processingIntentLabel(row.processing_preference, processingPreference))}</span></summary>
            <div class="ui-field-help model-role-capabilities" data-model-capabilities hidden></div>
            <label class="ui-field">Processing ${processingSelectHtml(`data-model-role-processing aria-label="${escapeHtml(row.slot.label)} processing"`, row.processing_preference)}</label>
            <div class="ui-field-help">Uses the same model and reasoning effort. An explicit native service choice takes precedence.</div>
            <div class="ui-field-help" data-processing-capability></div>
            <div class="model-role-context">
                <label class="ui-field">Window <input id="${escapeHtml(inputIdFor(row))}-context" class="ui-control" data-model-role-context type="number" min="0" step="1"
                    placeholder="Auto" value="${escapeHtml(row.context || '')}" aria-label="${escapeHtml(row.slot.label)} context window"></label>
                <div class="model-context-presets" data-context-presets hidden></div>
                <span data-model-context-note>${escapeHtml(modelContextNote(row.windowPreview))}</span>
                <button type="button" class="btn btn-default" data-window-clear hidden>Clear confirmation</button>
            </div>
            <div class="model-role-context">
                <label class="ui-field">Maximum response <input class="ui-control" data-response-limit type="number" min="0" step="1" placeholder="Auto" aria-label="${escapeHtml(row.slot.label)} maximum response"></label>
                <button type="button" class="btn btn-default" data-response-apply>Apply maximum</button>
                <span class="ui-field-help" data-response-note>Auto. Applies to this exact model and server; blank restores metadata.</span>
            </div></details>`;
    }

    function renderContextPresets(row, node) {
        const box = node.querySelector('[data-context-presets]');
        if (!box) return;
        const presets = contextTierPresets(currentItem(row), row.windowPreview);
        if (!presets.length) {
            box.hidden = true;
            if (box.innerHTML) box.innerHTML = '';
            return;
        }
        const activeVal = Number(row.context || 0);
        box.hidden = false;
        const existing = [...box.querySelectorAll('[data-context-preset]')];
        const sameKeys = existing.length === presets.length && existing.every((btn, idx) =>
            Number(btn.dataset.contextPreset) === presets[idx].value && btn.textContent === presets[idx].label
        );
        if (sameKeys) {
            for (let idx = 0; idx < presets.length; idx += 1) {
                const btn = existing[idx];
                const pressed = String(activeVal === presets[idx].value);
                if (btn.getAttribute('aria-pressed') !== pressed) btn.setAttribute('aria-pressed', pressed);
                const title = presets[idx].title || '';
                if (btn.title !== title) btn.title = title;
            }
            return;
        }
        box.innerHTML = presets.map((preset) =>
            `<button type="button" class="btn btn-default model-context-preset" data-context-preset="${preset.value}" title="${escapeHtml(preset.title || '')}" aria-pressed="${String(activeVal === preset.value)}">${escapeHtml(preset.label)}</button>`
        ).join('');
    }

    function rowHtml(row, index, total) {
        const isFallback = row.slot.slot === 'fallback';
        const inputId = inputIdFor(row);
        return `<div class="model-role-row" data-model-role="${escapeHtml(row.id)}">
            <div class="model-role-controls">
                ${browseModels ? '<label class="ui-field">Provider' : ''}${selectHtml(`data-model-role-source aria-label="${escapeHtml(row.slot.label)} ${browseModels ? 'provider' : 'source'}"`, sourceGroupsFor(row), sourceChoice(row.source))}${browseModels ? '</label><label class="ui-field">Model' : ''}
                ${modelChooserHtml(`id="${escapeHtml(inputId)}" data-model-role-model ${browseModels ? 'data-model-browse readonly' : ''} aria-label="${escapeHtml(row.slot.label)}${isFallback ? ` ${index + 1}` : ''}"`, row.model, `${hostId}-${row.id}-models`, [], { placeholder: row.slot.slot === 'main' ? 'Choose a model' : emptyUsesText(row) })}${browseModels ? '</label>' : ''}
                <select class="ui-control" data-model-role-account aria-label="${escapeHtml(row.slot.label)} account" ${sourceId(row) ? '' : 'hidden'}></select>
                ${isFallback ? `<span class="model-role-order"><button type="button" class="btn btn-default" data-model-up aria-label="Move fallback up" ${index === 0 ? 'disabled' : ''}>↑</button><button type="button" class="btn btn-default" data-model-down aria-label="Move fallback down" ${index === total - 1 ? 'disabled' : ''}>↓</button><button type="button" class="btn btn-default" data-model-remove aria-label="Remove fallback">Remove</button></span>` : ''}
            </div>
            <div class="model-role-notes"><span id="${escapeHtml(hostId)}-${escapeHtml(row.id)}-status" class="model-role-meta ui-field-help" data-model-role-status></span>${detailsHtml(row)}</div>
            <div class="ui-status ui-field-help" id="${escapeHtml(hostId)}-${escapeHtml(row.id)}-error" data-model-role-error data-tone="error" hidden></div>
        </div>`;
    }

    function render() {
        const element = host();
        if (!element || destroyed || !loaded) return;
        disposeChoosers();
        element.innerHTML = (showContext ? `<section class="model-role-group"><label class="ui-field">Processing
            ${processingSelectHtml('data-global-processing aria-label="Global processing"', processingPreference, { global: true })}</label>
            <p class="model-role-copy">Applies to new tasks. Fast permits accelerated paid service within existing limits. Economy may fall back to the ordinary rate. Model and reasoning effort stay the same.</p>
            <div class="ui-field-help">Keep route defaults preserves existing native choices. Explicit native service choices take precedence; the requested mode is not proof of the mode served.</div></section>` : '') + slots.map((slot) => {
            const matching = rows.filter((row) => row.slot.slot === slot.slot);
            const local = matching[0]?.local || false;
            return `<section class="model-role-group" data-model-role-group="${escapeHtml(slot.slot)}">
                <div class="model-role-head"><h4 title="${escapeHtml(slot.note || '')}">${escapeHtml(slot.label.replace(/ Model$/, ''))}</h4>
                    ${slot.settingsToggleId ? `<label class="local-toggle ui-field ui-field-inline"><input class="ui-checkbox" id="${escapeHtml(slot.settingsToggleId)}" type="checkbox" data-model-local aria-label="${escapeHtml(slot.label)} local runtime" ${local ? 'checked' : ''}> Local</label>` : ''}
                    ${browseModels ? '<label class="local-toggle ui-field ui-field-inline"><input class="ui-checkbox" type="checkbox" data-model-search> Search</label>' : ''}
                    ${slot.slot === 'fallback' ? '<button type="button" class="btn btn-default" data-model-add>Add fallback</button>' : ''}
                </div>
                ${browseModels ? '<p class="ui-field-help">Local uses the built-in local runtime on this machine.</p>' : ''}
                ${slot.slot === 'fallback' ? '<p class="model-role-copy">Tried in this order when the acting model refuses, cannot be reached or loses its answer. A wait starts only when none of them answers.</p>' : ''}
                ${isDecisionSlot(slot) ? `<p class="model-role-copy">${escapeHtml(slot.note || '')}</p>` : ''}
                ${matching.map((row, index) => rowHtml(row, index, matching.length)).join('')}
            </section>`;
        }).join('');
        element.querySelector('[data-global-processing]')?.addEventListener('change', (event) => {
            processingPreference = event.target.value; processingTouched = true; changed(); updateCatalogViews();
        });
        bindRows(element);
        disposeChoosers = bindModelChoosers(element);
        updateCatalogViews();
        for (const row of rows) void refreshRow(row);
    }

    function updateCatalogViews() {
        const element = host();
        if (!element || destroyed) return;
        const profiles = indexProfilesByHarness(store.snapshot);
        for (const row of rows) {
            const node = element.querySelector(`[data-model-role="${row.id}"]`);
            if (!node) continue;
            const responseIdentity = JSON.stringify([responseModel(row), row.local, row.account]);
            const windowIdentity = JSON.stringify([responseIdentity, row.context]);
            if (row.windowIdentity !== windowIdentity) {
                if (row.responseIdentity !== responseIdentity) row.windowPreview = null;
                if (showContext && !isDecisionSlot(row.slot)) void responseLimit(row, node);
                row.windowIdentity = windowIdentity;
            }
            if (row.responseIdentity && row.responseIdentity !== responseIdentity) {
                const field = node.querySelector('[data-response-limit]');
                if (field) { field.value = ''; responseEdits.delete(field); }
                const note = node.querySelector('[data-response-note]');
                if (note) note.textContent = 'Route changed; open details to read its maximum, or apply a new value.';
            }
            row.responseIdentity = responseIdentity;
            const source = node.querySelector('[data-model-role-source]');
        const sourceHtml = selectHtml('', sourceGroupsFor(row, {
                catalogKnown: catalog.sources_read_state === 'ok', accountsKnown: store.accountsKnown,
                hasConfiguredAccounts: accountRows(store.snapshot || {}).length > 0,
            }), sourceChoice(row.source));
            const options = sourceHtml.slice(sourceHtml.indexOf('>') + 1, sourceHtml.lastIndexOf('</select>'));
            if (source.innerHTML !== options) source.innerHTML = options;
            const account = node.querySelector('[data-model-role-account]');
            account.hidden = !sourceId(row);
            const credentialHarness = catalog.model_sources.find((entry) => entry.id === sourceId(row))?.credentialHarness || '';
            const pins = profileOptionsFor(profiles[credentialHarness], row.account, { accountsKnown: store.accountsKnown && Boolean(credentialHarness) });
            if (browseModels) for (const pin of pins) {
                if (pin.value) pin.disabled = !profiles[credentialHarness]?.some(profile => profile.id === pin.value && profile.enabled);
            }
            const accountHtml = selectHtml('', [{ options: pins }], row.account);
            const accountOptions = accountHtml.slice(accountHtml.indexOf('>') + 1, accountHtml.lastIndexOf('</select>'));
            if (account.innerHTML !== accountOptions) account.innerHTML = accountOptions;
            // An Off decision row keeps each suggestion's source, so picking one also chooses where it runs.
            const keepSource = isDecisionSlot(row.slot) && row.source === 'inherit';
            updateModelChooser(node.querySelector('[data-model-role-model]'), catalogModelOptions(itemsFor(row).map((item) => ({
                ...item, value: keepSource ? String(item.value || item.id) : parseModelSource(item.value || item.id).model,
            }))));
            const details = showContext && !isDecisionSlot(row.slot);
            if (details) {
                const capLine = modelCapabilitiesLine(currentItem(row));
                const capNode = node.querySelector('[data-model-capabilities]');
                if (capNode) { capNode.textContent = capLine; capNode.hidden = !capLine; }
                renderContextPresets(row, node);
                node.querySelector('[data-model-context-note]').textContent = modelContextNote(row.windowPreview);
                node.querySelector('[data-processing-summary]').textContent = processingIntentLabel(row.processing_preference, processingPreference);
                node.querySelector('[data-processing-capability]').textContent = processingCapabilityNote(row.processing_preference || processingPreference, currentItem(row)?.processing,
                    catalog.model_sources.find((source) => source.id === sourceId(row))?.processingPreferences);
            }
            const status = node.querySelector('[data-model-role-status]');
            const rowCatalog = catalogs.get(catalogKey(row));
            // A subscription row reports its own account read in full; an API row
            // sits under the section banner, so it keeps to the compact form.
            const own = Boolean(sourceId(row) && rowCatalog);
            const note = catalogReadNote(own ? rowCatalog : catalog, { compact: !own });
            status.textContent = row.local ? 'Uses the local runtime.'
                : keyNote(row) || note || (!row.model ? (row.slot.slot === 'main' ? 'Choose a model to continue.' : `${inheritLabel(row)}.`)
                    : sourceId(row) ? (rowCatalog?.read_state === 'ok' && !rowCatalog.items.length
                        ? 'No models were listed for this source. Your selection is kept.'
                        : 'Uses your subscription. No API key required.') : '');
            const errors = validationAttempted ? rowErrors(row) : [];
            const message = node.querySelector('[data-model-role-error]');
            Object.assign(message, { textContent: errors.map((error) => error.message).join(' '), hidden: !errors.length });
            for (const selector of ['[data-model-role-model]', '[data-model-role-context]']) {
                const field = node.querySelector(selector);
                field?.setAttribute('aria-describedby', `${status.id} ${message.id}`);
                field?.setAttribute('aria-invalid', String(errors.some((error) => error.field === selector)));
            }
        }
    }

    async function refreshRow(row, { force = false } = {}) {
        if (!sourceId(row) || destroyed) return;
        const key = catalogKey(row);
        if (requests.has(key) || (!force && catalogs.has(key))) return requests.get(key)?.promise;
        const query = new URLSearchParams({ source_id: sourceId(row) });
        if (row.account) query.set('credential_profile_id', row.account);
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), MODEL_CATALOG_TIMEOUT_MS);
        const promise = Promise.resolve().then(() => catalogFetch(`/api/model-catalog?${query}`, { cache: 'no-store', signal: controller.signal }))
            .then((data) => { if (!destroyed) {
                if (!Array.isArray(data?.items)) throw new Error(data?.error || 'Model catalog response has no model list');
                catalogs.set(key, mergeModelCatalog(catalogs.get(key), data));
                if (Array.isArray(data.model_sources)) catalog.model_sources = mergeModelCatalog(catalog, data).model_sources;
            } })
            .catch((error) => { if (!destroyed) catalogs.set(key, mergeModelCatalog(catalogs.get(key), {
                read_state: 'transport', errors: [{ error: error.message || String(error) }],
            })); })
            .finally(() => { clearTimeout(timer); requests.delete(key); updateCatalogViews(); });
        requests.set(key, { promise, controller });
        return promise;
    }

    function refreshApiCatalog() {
        // The existing endpoint reads configured API catalogs together. Only a
        // room-provider change requests it; typing/status paints do not refetch.
        requests.get('api')?.controller.abort();
        const controller = new AbortController(), request = { controller };
        const current = () => !destroyed && requests.get('api') === request;
        const timer = setTimeout(() => controller.abort(), MODEL_CATALOG_TIMEOUT_MS);
        requests.set('api', request);
        request.promise = Promise.resolve().then(() => catalogFetch('/api/model-catalog', { cache: 'no-store', signal: controller.signal }))
            .then(data => { if (current()) {
                if (!Array.isArray(data?.items)) throw Error(data?.error || 'Model catalog response has no model list');
                catalog = mergeModelCatalog(catalog, data);
            } })
            .catch(error => { if (current()) catalog = mergeModelCatalog(catalog, {
                read_state: 'transport', errors: [{ error: error.message || String(error) }],
            }); })
            .finally(() => { clearTimeout(timer); if (current()) { requests.delete('api'); updateCatalogViews(); } });
    }

    async function responseLimit(row, node, apply = false) {
        // A queued disclosure preview must not supersede an explicit Apply.
        if (!apply && row.responseApplying) return;
        const field = node.querySelector('[data-response-limit]');
        const note = node.querySelector('[data-response-note]');
        const value = Number(field.value || 0);
        if (apply && (field.validity.badInput || !Number.isSafeInteger(value) || value < 0)) {
            note.textContent = 'Maximum response must be a positive whole number, or Auto.';
            field.setAttribute('aria-invalid', 'true'); return;
        }
        const model = responseModel(row);
        if (!model || model.endsWith('::')) { note.textContent = 'Choose a model to check its maximum response.'; return; }
        const identity = JSON.stringify([model, row.local, row.account, row.context]);
        const draft = field.value;
        const sequence = row.responseSequence = (row.responseSequence || 0) + 1;
        if (apply) row.responseApplying = sequence;
        const current = () => !destroyed && sequence === row.responseSequence && node.isConnected
            && identity === JSON.stringify([responseModel(row), row.local, row.account, row.context]);
        let saved = false;
        try {
            const data = await apiClient.responseLimitPreview({ model, local: row.local, account: row.account,
                role: row.slot.slot, window: Number(row.context || 0) });
            if (!current()) return;
            if (!data.response_limit || !data.route) throw new Error('Maximum response is not checked');
            row.windowPreview = data;
            node.querySelector('[data-model-context-note]').textContent = modelContextNote(data);
            renderContextPresets(row, node);
            node.querySelector('[data-window-clear]').hidden = !data.window_ack;
            let evidence = data.response_limit;
            if (apply) {
                const result = await apiClient.ownerCapabilityAck({ ...data.route, route_fp: evidence.route_fp, max_output_tokens: value });
                if (!current()) return;
                if (!result.ok) throw new Error(result.error || 'Maximum response could not be saved');
                evidence = result.ack;
                saved = true;
            }
            // Edits can precede the deferred toggle which starts this read.
            if (!apply && !responseEdits.has(field) && field.value === draft) field.value = evidence.source === 'owner_ack' ? String(evidence.max_output_tokens || '') : '';
            field.setAttribute('aria-invalid', 'false');
            const source = evidence.source === 'owner_ack' ? 'your maximum' : 'model metadata';
            const endpoint = data.route.base_url ? new URL(data.route.base_url) : null;
            const server = endpoint ? ` Server: ${endpoint.host}${endpoint.pathname.replace(/\/$/, '')}.` : '';
            note.textContent = `${evidence.max_output_tokens && !evidence.stale ? `${evidence.max_output_tokens.toLocaleString('en-US')} tokens · ${source}` : 'Auto: maximum response unknown'}.${server} Context window is separate.${data.route.provider === 'claudexor' ? ' Planning allowance only; the native engine controls its response.' : ''}`;
        } catch (error) { if (current()) note.textContent = error.message; }
        finally {
            if (row.responseApplying === sequence) row.responseApplying = 0;
            if (saved && current()) void responseLimit(row, node);
        }
    }

    function bindRows(element) {
        for (const row of rows) {
            const node = element.querySelector(`[data-model-role="${row.id}"]`);
            node.querySelector('[data-model-role-source]').addEventListener('change', (event) => {
                row.source = sourceFromChoice(event.target.value); row.model = ''; row.account = ''; row.context = 0;
                changed(row.slot.slot); render();
                if (browseModels && !sourceId(row)) refreshApiCatalog();
                host()?.querySelector(`[data-model-role="${row.id}"] [data-model-role-model]`)?.focus();
            });
            node.querySelector('.model-role-details')?.addEventListener('toggle', (event) => {
                if (event.target.open) void responseLimit(row, node);
            });
            node.querySelector('[data-window-clear]')?.addEventListener('click', async () => {
                const preview = row.windowPreview;
                if (!preview?.window_route) return;
                try {
                    const result = await apiClient.ownerCapabilityAck({ ...preview.window_route, window_tokens: 0 });
                    if (!result.ok) throw new Error(result.error || 'Confirmation could not be cleared');
                    if (!destroyed && node.isConnected) await responseLimit(row, node);
                } catch (error) {
                    if (!destroyed && node.isConnected) node.querySelector('[data-model-context-note]').textContent = error.message;
                }
            });
            node.querySelector('[data-response-apply]')?.addEventListener('click', () => { void responseLimit(row, node, true); });
            node.querySelector('[data-response-limit]')?.addEventListener('input', (event) => { responseEdits.add(event.target); });
            const input = getDoc().getElementById(inputIdFor(row));
            input.addEventListener('input', () => {
                row.model = input.value;
                const cap = node.querySelector('[data-response-limit]');
                if (cap) { cap.value = ''; responseEdits.delete(cap); }
                const capNote = node.querySelector('[data-response-note]');
                if (capNote) capNote.textContent = 'Route changed; open details to read its maximum, or apply a new value.';
                if (row.source === 'inherit' && row.model) row.source = effectiveSource(row);
                if (!row.model && !['main', 'fallback'].includes(row.slot.slot)) row.source = 'inherit';
                if (row.model.includes('::')) {
                    Object.assign(row, parseModelSource(row.model));
                    // A picked decision model chose its source too; the field then shows the model alone.
                    if (isDecisionSlot(row.slot)) input.value = row.model;
                }
                changed(row.slot.slot); updateCatalogViews();
                for (const item of rows) void refreshRow(item);
            });
            node.querySelector('[data-model-role-account]').addEventListener('change', (event) => {
                row.account = event.target.value; changed(row.slot.slot); updateCatalogViews(); void refreshRow(row);
            });
            node.querySelector('[data-model-role-context]')?.addEventListener('input', (event) => {
                row.context = event.target.value; changed(row.slot.slot); updateCatalogViews();
            });
            node.querySelector('[data-context-presets]')?.addEventListener('click', (event) => {
                const button = event.target?.closest?.('[data-context-preset]');
                if (!button) return;
                const field = node.querySelector('[data-model-role-context]');
                if (!field) return;
                const next = Number(button.dataset.contextPreset || 0);
                field.value = next > 0 ? String(next) : '';
                row.context = field.value;
                const EventCtor = getDoc()?.defaultView?.Event || globalThis.Event;
                for (const type of ['input', 'change']) {
                    field.dispatchEvent?.(typeof EventCtor === 'function' ? new EventCtor(type, { bubbles: true }) : { type, target: field });
                }
            });
            node.querySelector('[data-model-role-processing]')?.addEventListener('change', (event) => {
                row.processing_preference = event.target.value; changed(row.slot.slot); updateCatalogViews();
            });
            for (const [selector, delta] of [['[data-model-up]', -1], ['[data-model-down]', 1]]) {
                node.querySelector(selector)?.addEventListener('click', () => {
                    const index = rows.indexOf(row);
                    [rows[index], rows[index + delta]] = [rows[index + delta], rows[index]];
                    changed(); render();
                    host()?.querySelector(`[data-model-role="${row.id}"] ${selector}`)?.focus();
                });
            }
            node.querySelector('[data-model-remove]')?.addEventListener('click', () => {
                const siblings = rows.filter((entry) => entry.slot === row.slot);
                const next = siblings[siblings.indexOf(row) + 1] || siblings[siblings.indexOf(row) - 1];
                rows = rows.filter((entry) => entry !== row); changed(); render();
                // The caret moves to the fallback now in this place, else to Add (DESIGN "List editors").
                const shown = next && host()?.querySelector(`[data-model-role="${next.id}"]`);
                if (shown) revealNewRow(shown, shown.querySelector('[data-model-role-model]'));
                else host()?.querySelector('[data-model-add]')?.focus();
            });
        }
        element.querySelectorAll('[data-model-role-group]').forEach((group) => {
            const slot = slots.find((entry) => entry.slot === group.dataset.modelRoleGroup);
            group.querySelector('[data-model-search]')?.addEventListener('change', (event) => {
                for (const input of group.querySelectorAll('[data-model-role-model]')) setModelChooserSearch(input, event.target.checked);
            });
            group.querySelector('[data-model-local]')?.addEventListener('change', (event) => {
                rows.filter((row) => row.slot === slot).forEach((row) => { row.local = event.target.checked; });
                changed(); updateCatalogViews();
            });
            group.querySelector('[data-model-add]')?.addEventListener('click', () => {
                const row = rowState(slot, '', rows.filter((entry) => entry.slot === slot).length);
                row.account = ''; row.context = 0; row.processing_preference = '';
                rows.push(row); changed(); render();
                const added = host()?.querySelector(`[data-model-role="${row.id}"]`);
                revealNewRow(added, added?.querySelector('[data-model-role-model]'));
            });
        });
    }

    return {
        load(value, contract = {}) {
            validationAttempted = false;
            settings = { ...value }; slots = contract.modelSlots || slots;
            processingPreference = String(settings[PROCESSING_PREFERENCE_KEY] || ''); processingTouched = false;
            providerProfiles = contract.providerProfiles || providerProfiles;
            connections = apiConnections(settings, providerProfiles);
            apiProviders = configuredApiProviders(settings, providerProfiles);
            rows = [];
            for (const slot of slots) {
                if (slot.slot === 'fallback') {
                    String(settings[slot.settingKey] || '').split(',').map((entry) => entry.trim()).filter(Boolean)
                        .forEach((entry, index) => rows.push(rowState(slot, entry, index)));
                } else rows.push(rowState(slot, settings[slot.settingKey]));
            }
            loaded = true; render();
        },
        mount() {
            if (!disposeStatus) disposeStatus = bindStatusSurface(store, { elementId: hostId, doc: getDoc,
                listener: updateCatalogViews });
            render();
        },
        adoptCatalog(data = {}) {
            catalog = mergeModelCatalog(catalog, data);
            if (Array.isArray(data.items)) {
                for (const row of rows) void refreshRow(row, { force: true });
            }
            updateCatalogViews();
        },
        collect,
        validateAll,
        noteSaveAttempt() { validationAttempted = true; updateCatalogViews(); },
        validate() {
            return validateAll()[0] || '';
        },
        destroy() {
            destroyed = true; disposeStatus?.(); disposeStatus = null;
            disposeChoosers();
            for (const request of requests.values()) request.controller.abort();
        },
    };
}
