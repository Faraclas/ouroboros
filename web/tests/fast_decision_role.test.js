import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createModelRolesEditor, FAST_DECISION_SLOT, inheritTargetOf } from '../modules/model_roles.js';
import { mergeModelCatalog } from '../modules/settings_catalog.js';
import { SAFETY_MODEL_KEYS } from '../modules/consciousness_api.js';
import { takeCheckerChanges } from '../modules/settings_safety.js';

const { contract } = JSON.parse(readFileSync(new URL('./fixtures/onboarding_bootstrap.json', import.meta.url)));
const KEY = 'OUROBOROS_MODEL_FAST_DECISION';
const DECIDER = 'openai-compatible@azure-openai::decision-1-1';

test('Fast decision is a Settings-only role whose empty value is Off, not an inherited slot', () => {
    assert.equal(inheritTargetOf(FAST_DECISION_SLOT), 'none');
    assert.equal(FAST_DECISION_SLOT.modality, 'decisions');
    assert.equal(FAST_DECISION_SLOT.settingsToggleId, '', 'no Local toggle');
    assert.ok(!contract.modelSlots.some((slot) => slot.settingKey === KEY), 'onboarding never writes or clears it');
});

test('the editor keeps an empty Fast decision empty and a chosen decision model exact', () => {
    const slots = [...contract.modelSlots, FAST_DECISION_SLOT];
    for (const value of ['', DECIDER]) {
        const editor = createModelRolesEditor({ hostId: 'test', doc: () => null });
        editor.load({ OUROBOROS_MODEL: 'openai::main', [KEY]: value }, { ...contract, modelSlots: slots });
        const after = editor.collect();
        assert.equal(after[KEY], value);
        assert.ok(!('USE_LOCAL_FAST_DECISION' in after));
        assert.ok(!Object.keys(after.OUROBOROS_MODEL_ACCOUNTS || {}).includes('fast_decision'));
        editor.destroy();
    }
});

test('decision models survive a failed catalog read like chat models do', () => {
    const first = mergeModelCatalog({}, { items: [], decision_models: [{ value: DECIDER, id: 'decision-1-1' }] });
    assert.deepEqual(first.decision_models.map((item) => item.value), [DECIDER]);
    const failed = mergeModelCatalog(first, { read_state: 'transport', errors: [{ error: 'offline' }] });
    assert.deepEqual(failed.decision_models.map((item) => item.value), [DECIDER]);
});

test('a Models save of Fast decision travels in the owner checker transaction', () => {
    assert.ok(SAFETY_MODEL_KEYS.includes(KEY));
    const body = { [KEY]: DECIDER, OUROBOROS_MODEL: 'openai::main' };
    const taken = takeCheckerChanges(body, { [KEY]: '', OUROBOROS_MODEL: 'openai::main' }, null);
    assert.deepEqual(taken.settings, { [KEY]: DECIDER });
    assert.ok(!(KEY in body), 'removed from the generic body');
    assert.match(taken.saved, /Fast decision model saved as decision-1-1/);
    const off = takeCheckerChanges({ [KEY]: '' }, { [KEY]: DECIDER }, null);
    assert.equal(off.saved, 'Fast decision model turned off.');
});
