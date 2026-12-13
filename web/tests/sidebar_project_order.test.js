import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import { hierarchyRows } from '../modules/project_hierarchy.js';

const appSource = fs.readFileSync(new URL('../app.js', import.meta.url), 'utf8');

function liftRenderProjectsNav() {
    const start = appSource.indexOf('function renderProjectsNav(');
    assert.notEqual(start, -1, 'renderProjectsNav missing');
    let depth = 0, i = appSource.indexOf('{', start);
    for (; i < appSource.length; i++) {
        if (appSource[i] === '{') depth++;
        else if (appSource[i] === '}' && --depth === 0) return appSource.slice(start, i + 1);
    }
    throw new Error('unterminated renderProjectsNav');
}

function makeHarness() {
    const context = vm.createContext({
        state: { projectSeenRevision: {}, projectChatIds: new Set() },
        panes: { keeps: () => false, visible: () => false, closeOne() {} },
        projectActivityIndex: {},
        knownProjectsJson: '',
        lastProjectRows: [],
        paintProjectsNav() {},
        syncNavigationState() {},
        refreshSharedProjectSeen() {},
        acknowledgeProjectAfterPaint() {},
        patchProjectActivityMarkers() {},
    });
    vm.runInContext(liftRenderProjectsNav(), context);
    return {
        render(projects) {
            context.renderProjectsNav(projects, projects.map(p => p.chat_id));
            return hierarchyRows(context.lastProjectRows);
        },
    };
}

test('sidebar projects stay in alphabetical order within pinned and unpinned groups regardless of unread or recency', () => {
    const h = makeHarness();
    const sample = [
        { id: 'speed', name: 'Speed and Efficiency', chat_id: 1, lifecycle: 'active', last_active_at: '2026-12-13T01:00:00Z', visible_revision: 5 },
        { id: 'vd', name: 'Viper Discord', chat_id: 2, lifecycle: 'active', last_active_at: '2026-12-13T00:50:00Z', visible_revision: 0 },
        { id: 'sr', name: 'Safety Reliability', chat_id: 3, lifecycle: 'active', last_active_at: '2026-12-13T00:40:00Z', visible_revision: 0 },
        { id: 'vi', name: 'Viper Interface', chat_id: 4, lifecycle: 'active', last_active_at: '2026-12-13T00:30:00Z', visible_revision: 0 },
        { id: 'pw', name: 'Project Workspace', chat_id: 5, parent_id: 'vi', lifecycle: 'active', last_active_at: '2026-12-13T00:25:00Z', visible_revision: 0 },
        { id: 'phf', name: 'Provider Hierarchy & Fallback', chat_id: 6, lifecycle: 'active', last_active_at: '2026-12-13T00:20:00Z', visible_revision: 0 },
        { id: 'prr', name: 'Project Registry Recovery', chat_id: 7, lifecycle: 'active', last_active_at: '2026-12-13T00:10:00Z', visible_revision: 0 },
        { id: 'pb', name: 'Provider Backends', chat_id: 8, lifecycle: 'active', last_active_at: '2026-12-13T00:05:00Z', visible_revision: 2 },
    ];
    const ids = (rows) => rows.map(r => r.project.id);
    assert.deepEqual(ids(h.render(sample)), ['prr', 'pb', 'phf', 'sr', 'speed', 'vd', 'vi', 'pw']);

    // Reading 'speed' or bumping 'pb' recency does not rearrange the list.
    const updated = sample.map(p => (
        p.id === 'pb' ? { ...p, last_active_at: '2026-12-13T02:00:00Z', visible_revision: 9 }
            : p.id === 'speed' ? { ...p, visible_revision: 0 }
                : p
    ));
    assert.deepEqual(ids(h.render(updated)), ['prr', 'pb', 'phf', 'sr', 'speed', 'vd', 'vi', 'pw']);

    // Pinned projects lead alphabetically, followed by unpinned projects alphabetically.
    const withPins = updated.map(p => (
        p.id === 'vd' || p.id === 'sr' ? { ...p, pinned: true } : p
    ));
    assert.deepEqual(ids(h.render(withPins)), ['sr', 'vd', 'prr', 'pb', 'phf', 'speed', 'vi', 'pw']);
});
