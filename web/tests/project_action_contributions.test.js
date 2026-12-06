// Seam S1 UI rendering: project.action contributions appear in the Sidebar project row menu
// (project_create.js) and Dashboard Projects detail actions (projects_manager.js) without
// hardcoding any extension name.
import assert from 'node:assert/strict';
import test from 'node:test';
import { openProjectRowMenu } from '../modules/project_create.js';
import { initProjectsManager } from '../modules/projects_manager.js';
import { installDomDouble } from './dom_double.js';

function patchDomForProjectModules(env) {
    const { doc, el } = env;
    // Minimal extras used by project_create.js / projects_manager.js beyond dom_double.js
    const origCreate = doc.createElement.bind(doc);
    doc.createElement = (tag) => {
        const node = origCreate(tag);
        let html = '';
        Object.defineProperty(node, 'innerHTML', {
            get: () => html,
            set: (val) => {
                html = String(val || '');
                // Parse simple <div/button/header/form/section/p/span/nav ...> needed for querySelector
                node.children.length = 0;
                const re = /<(button|div|header|form|section|nav|p|span|select|input|label|h[1-6]|details|summary|strong|a|ul|li|textarea|option)\b([^>]*)>([^<]*)/gi;
                let m;
                while ((m = re.exec(html))) {
                    const child = doc.createElement(m[1]);
                    const attrs = m[2] || '';
                    const text = m[3] || '';
                    if (text) child.textContent = text;
                    for (const am of attrs.matchAll(/([a-z0-9_-]+)(?:="([^"]*)")?/gi)) {
                        const [, k, v = ''] = am;
                        if (k === 'class') child.className = v;
                        else child.setAttribute(k, v);
                    }
                    node.appendChild(child);
                }
            },
            configurable: true,
        });
        node.append = (...items) => {
            for (const item of items) {
                if (typeof item === 'string') node.textContent += item;
                else if (item) node.appendChild(item);
            }
        };
        node.prepend = (...items) => {
            for (const item of items.reverse()) {
                if (item && typeof item !== 'string') {
                    item.parent = node;
                    node.children.unshift(item);
                }
            }
        };
        node.replaceChildren = (...items) => {
            node.children.length = 0;
            node.append(...items);
        };
        node.after = (...items) => {
            if (!node.parent) return;
            const idx = node.parent.children.indexOf(node);
            if (idx < 0) return;
            for (let i = 0; i < items.length; i++) {
                const it = items[i];
                it.parent = node.parent;
                node.parent.children.splice(idx + 1 + i, 0, it);
            }
        };
        Object.defineProperty(node, 'lastElementChild', {
            get: () => node.children[node.children.length - 1] || null,
            configurable: true,
        });
        Object.defineProperty(node, 'isConnected', {
            get: () => {
                for (let p = node; p; p = p.parent) if (p === doc.body) return true;
                return false;
            },
            configurable: true,
        });
        if (['input', 'textarea', 'select'].includes(String(tag).toLowerCase())) node.value ??= '';
        node.classList.replace = (oldCls, newCls) => {
            node.classList.remove(oldCls);
            node.classList.add(newCls);
        };
        node.getClientRects = () => (node.hidden ? [] : [{ width: 100, height: 24 }]);
        return node;
    };
    const origBody = doc.body;
    origBody.append = (...items) => items.forEach((it) => it && origBody.appendChild(it));
    globalThis.window.innerWidth = 1280;
    globalThis.window.innerHeight = 800;
    globalThis.window.requestAnimationFrame = (fn) => { fn(0); return 1; };
    globalThis.window.cancelAnimationFrame = () => {};
    return { doc, el };
}

test('openProjectRowMenu renders project.action contributions and invokes onProjectAction on click', () => {
    const env = installDomDouble();
    try {
        const { doc } = patchDomForProjectModules(env);
        const anchor = doc.createElement('button');
        doc.body.appendChild(anchor);
        const project = { id: 'proj-42', name: 'Demo Project', pinned: false, lifecycle: 'active' };
        const invoked = [];
        const contrib = {
            key: 'ext:open-view',
            skill: 'ext',
            label: 'Open View',
            title: 'Open in a new window',
            placement: 'project.action',
            action: { verb: 'open.window', url: '/api/extensions/ext/app' },
        };
        const opened = openProjectRowMenu(project, {
            apiClient: {},
            anchorEl: anchor,
            projectActions: [contrib],
            onProjectAction: (entry, proj) => invoked.push({ key: entry.key, projectId: proj.id }),
        });
        assert.equal(opened, true);
        const menu = doc.body.querySelector('.project-row-menu');
        assert.ok(menu, 'menu mounted in document.body');
        const btn = menu.querySelector('[data-prm="contribution"]');
        assert.ok(btn, 'contributed menuitem rendered');
        assert.equal(btn.textContent, 'Open View');
        assert.equal(btn.title, 'Open in a new window');
        assert.equal(btn.dataset.contributionKey, 'ext:open-view');
        btn.emit('click', {});
        assert.deepEqual(invoked, [{ key: 'ext:open-view', projectId: 'proj-42' }]);
    } finally {
        env.restore();
    }
});

test('initProjectsManager renders project.action contributions for active projects and updates on store change', async () => {
    const env = installDomDouble();
    const origFetch = globalThis.fetch;
    try {
        const { doc } = patchDomForProjectModules(env);
        const mount = doc.createElement('div');
        doc.body.appendChild(mount);

        const activeProject = {
            id: 'proj-7',
            name: 'Alpha',
            lifecycle: 'active',
            pinned: false,
            resources: [],
            history_summary: {},
            cognition: {},
            cleanup_history: [],
        };
        const jsonResponse = (body) => ({
            ok: true,
            status: 200,
            headers: { get: (k) => (k.toLowerCase() === 'content-type' ? 'application/json' : null) },
            text: async () => JSON.stringify(body),
            json: async () => body,
        });
        globalThis.fetch = async (url) => {
            const u = String(url);
            if (u.includes('/api/projects/catalog')) {
                return jsonResponse({ projects: [activeProject], total: 1, has_more: false });
            }
            if (u.includes('/api/projects/proj-7/detail')) {
                return jsonResponse({ project: activeProject });
            }
            return jsonResponse({});
        };

        let items = [];
        const listeners = new Set();
        const contributions = {
            byPlacement: (name) => (name === 'project.action' ? items : []),
            onChange: (fn) => { listeners.add(fn); return () => listeners.delete(fn); },
        };
        const invoked = [];
        const state = { activePage: 'dashboard', dashboardActiveSubtab: 'projects' };
        const manager = initProjectsManager({
            mount,
            state,
            contributions,
            onProjectAction: (entry, proj) => invoked.push({ key: entry.key, projectId: proj.id }),
        });

        await manager.select('proj-7');
        assert.equal(mount.querySelectorAll('[data-pm-contribution]').length, 0, 'no buttons before contribution arrives');

        items = [{
            key: 'ext:launch',
            skill: 'ext',
            label: 'Launch Tool',
            title: 'Open tool window',
            placement: 'project.action',
            action: { verb: 'open.window', url: '/api/extensions/ext/app' },
        }];
        for (const fn of listeners) fn();

        const buttons = mount.querySelectorAll('[data-pm-contribution]');
        assert.equal(buttons.length, 1, 'contributed button rendered on store update');
        assert.equal(buttons[0].textContent, 'Launch Tool');
        assert.equal(buttons[0].title, 'Open tool window');
        buttons[0].emit('click', {});
        assert.deepEqual(invoked, [{ key: 'ext:launch', projectId: 'proj-7' }]);

        manager.destroy();
        assert.equal(listeners.size, 0, 'destroy unsubscribes from contributions store');
    } finally {
        globalThis.fetch = origFetch;
        env.restore();
    }
});
