/** Phase 1 Route-to-Discord switch widget and Main sidebar footer control. */

/**
 * Accessible toggle switch control used in both the Main sidebar footer and
 * Project info popover top-right. Never mutates state optimistically without
 * server confirmation; shows disabled state while in flight.
 */
export function createDiscordSwitch({
    doc = document,
    label = 'Route to Discord',
    title = '',
    initial = false,
    compact = false,
    onToggle = null,
} = {}) {
    let checked = Boolean(initial);
    let busy = false;
    let dead = false;

    const button = doc.createElement('button');
    button.type = 'button';
    button.role = 'switch';
    button.setAttribute('role', 'switch');
    button.className = compact ? 'viper-discord-switch viper-discord-switch--compact' : 'viper-discord-switch';
    button.setAttribute('aria-checked', String(checked));
    button.dataset.checked = checked ? 'true' : 'false';
    if (title) button.title = title;

    const text = doc.createElement('span');
    text.className = 'viper-discord-switch-label';
    text.textContent = label;

    const track = doc.createElement('span');
    track.className = 'viper-discord-switch-track';
    track.setAttribute('aria-hidden', 'true');
    const thumb = doc.createElement('span');
    thumb.className = 'viper-discord-switch-thumb';
    track.append(thumb);

    button.append(text, track);

    function paint() {
        button.setAttribute('aria-checked', String(checked));
        button.dataset.checked = checked ? 'true' : 'false';
        button.disabled = busy;
    }

    async function handleClick() {
        if (dead || busy || typeof onToggle !== 'function') return;
        const desired = !checked;
        busy = true;
        paint();
        try {
            const confirmed = await onToggle(desired);
            if (!dead && typeof confirmed === 'boolean') {
                checked = confirmed;
            }
        } finally {
            if (!dead) {
                busy = false;
                paint();
            }
        }
    }

    button.addEventListener('click', handleClick);

    return {
        element: button,
        button,
        getChecked: () => checked,
        isBusy: () => busy,
        setChecked(next) {
            if (dead || busy) return;
            checked = Boolean(next);
            paint();
        },
        destroy() {
            dead = true;
            button.removeEventListener('click', handleClick);
        },
    };
}

/**
 * Mount the Main global Route-to-Discord toggle in `.sidebar-foot` above `.viper-sidebar-art`.
 */
export function createSidebarDiscordToggle({
    sidebar = null,
    api = null,
    onChanged = null,
    showToast = null,
} = {}) {
    const foot = sidebar?.querySelector?.('.sidebar-foot');
    if (!foot) return null;
    const doc = foot.ownerDocument;
    const wrap = doc.createElement('div');
    wrap.className = 'sidebar-discord-route';
    wrap.id = 'sidebar-route-to-discord';

    const control = createDiscordSwitch({
        doc,
        label: 'Route to Discord',
        title: 'Route blocking questions and completion/failure alerts to Discord (toggles Main and all active projects)',
        initial: false,
        onToggle: async (desired) => {
            try {
                const res = await api?.ownerRouteToDiscord?.({ enabled: desired });
                const confirmed = typeof res?.enabled === 'boolean' ? res.enabled : desired;
                onChanged?.(confirmed);
                return confirmed;
            } catch (error) {
                showToast?.(`Could not update Route to Discord: ${error?.message || 'request failed'}`);
                return control.getChecked();
            }
        },
    });

    wrap.append(control.element);
    const art = foot.querySelector('.viper-sidebar-art');
    if (art) art.before(wrap);
    else foot.append(wrap);

    return {
        element: wrap,
        button: control.button,
        update(enabled) {
            if (typeof enabled === 'boolean') control.setChecked(enabled);
        },
        destroy() {
            control.destroy();
            wrap.remove();
        },
    };
}
