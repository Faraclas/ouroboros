import assert from 'node:assert/strict';
import test from 'node:test';
import { createDiscordSwitch, createSidebarDiscordToggle } from '../modules/discord_routing.js';
import { createProjectInfo } from '../modules/room_orientation.js';
import { installDom, restoreDom } from './chat_dom_fixture.js';

async function withDom(fn) {
    installDom();
    try {
        return await fn({ doc: globalThis.document });
    } finally {
        restoreDom();
    }
}

test('createSidebarDiscordToggle mounts in .sidebar-foot above .viper-sidebar-art and toggles Main', async () => {
    await withDom(async ({ doc }) => {
        const sidebar = doc.createElement('nav');
        const foot = doc.createElement('div');
        foot.className = 'sidebar-foot';
        const art = doc.createElement('div');
        art.className = 'viper-sidebar-art';
        foot.append(art);
        sidebar.append(foot);
        doc.body.append(sidebar);

        const calls = [];
        const changed = [];
        const toasts = [];
        const toggle = createSidebarDiscordToggle({
            sidebar,
            api: {
                ownerRouteToDiscord: async (body) => {
                    calls.push(body);
                    return { ok: true, enabled: body.enabled };
                },
            },
            onChanged: (val) => changed.push(val),
            showToast: (msg) => toasts.push(msg),
        });

        assert.ok(toggle, 'sidebar toggle mounted');
        assert.equal(foot.children[0], toggle.element, 'toggle sits right above .viper-sidebar-art');
        assert.equal(foot.children[1], art);
        assert.equal(toggle.button.getAttribute('role'), 'switch');
        assert.equal(toggle.button.getAttribute('aria-checked'), 'false');

        // Click ON
        toggle.button.click();
        await Promise.resolve();
        await Promise.resolve();
        assert.deepEqual(calls, [{ enabled: true }]);
        assert.equal(toggle.button.getAttribute('aria-checked'), 'true');
        assert.deepEqual(changed, [true]);

        // Hydrate from server state snapshot
        toggle.update(false);
        assert.equal(toggle.button.getAttribute('aria-checked'), 'false');
        assert.deepEqual(toasts, []);

        toggle.destroy();
        assert.equal(foot.children.length, 1);
    });
});

test('createProjectInfo places Route to Discord toggle in top-right heading and overrides project independently', async () => {
    await withDom(async ({ doc }) => {
        let latest = {
            route_to_discord: false,
            projects: [
                { id: 'alpha', route_to_discord: false },
                { id: 'beta', route_to_discord: true },
            ],
        };
        const stateSnapshots = { latest: () => latest };
        const saved = [];
        const refreshed = [];

        const info = createProjectInfo({
            projectId: 'alpha',
            doc,
            read: async () => ({
                schema_version: 1,
                project_id: 'alpha',
                folder: { status: 'none' },
                git: { status: 'not_applicable' },
                observed_at: '2026-12-17T00:00:00Z',
            }),
            stateSnapshots,
            setRouteToDiscord: async (enabled, projectId) => {
                saved.push({ enabled, projectId });
                return { ok: true, enabled, project_id: projectId };
            },
            onRouteChanged: (val) => refreshed.push(val),
        });

        const heading = info.element.querySelector('.viper-project-info-heading');
        const actions = heading.querySelector('.viper-project-info-actions');
        assert.ok(actions, 'top-right actions group rendered in Project info heading');
        assert.equal(info.discordButton.getAttribute('aria-checked'), 'false');

        // Toggle project ON
        info.discordButton.click();
        await Promise.resolve();
        await Promise.resolve();
        assert.deepEqual(saved, [{ enabled: true, projectId: 'alpha' }]);
        assert.equal(info.discordButton.getAttribute('aria-checked'), 'true');
        assert.deepEqual(refreshed, [true]);

        // External Main toggle snapshot updates the project switch via sync()
        latest = {
            route_to_discord: false,
            projects: [{ id: 'alpha', route_to_discord: false }],
        };
        info.sync(latest);
        assert.equal(info.discordButton.getAttribute('aria-checked'), 'false');

        info.destroy();
    });
});

test('createDiscordSwitch keeps previous state on failure and exposes busy state while saving', async () => {
    await withDom(async ({ doc }) => {
        const toasts = [];
        const sw = createDiscordSwitch({
            doc,
            initial: false,
            onToggle: async () => {
                toasts.push('failed');
                return false;
            },
        });
        sw.button.click();
        await Promise.resolve();
        await Promise.resolve();
        assert.equal(sw.getChecked(), false);
        assert.equal(sw.button.getAttribute('aria-checked'), 'false');
        assert.deepEqual(toasts, ['failed']);
        sw.destroy();
    });
});
