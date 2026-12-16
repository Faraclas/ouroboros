import { tr } from './i18n.js';

const unavailable = 'project_registry_unavailable';

/** A separate document reader. Its rows never enter the feed, composer or history receipts. */
export function createRoomArchive(historyButton, { fetchPage, retryHistory }) {
    const doc = historyButton.ownerDocument;
    const button = doc.createElement('button');
    button.className = historyButton.className;
    button.type = 'button';
    button.hidden = true;
    const syncButtonLabel = () => { button.textContent = tr('history.archive.open', 'Open read-only archive'); };
    syncButtonLabel();
    button.setAttribute('aria-haspopup', 'dialog');
    historyButton.after(button);
    const win = doc.defaultView;
    win?.addEventListener('ouro:language-changed', syncButtonLabel);
    let active = null;

    function finish(current) {
        if (active !== current) return;
        active = null;
        current.request?.abort();
        if (current.dialog.open) current.dialog.close();
        current.dialog.remove();
        const target = button.hidden ? historyButton : button;
        if (target.isConnected && !target.hidden) target.focus({ preventScroll: true });
    }

    function close() {
        if (active) finish(active);
    }

    function make(tag, className = '', text) {
        const node = doc.createElement(tag);
        node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    function control(text) {
        const node = make('button', 'btn btn-default', text);
        node.type = 'button';
        return node;
    }

    function open() {
        if (button.hidden || active) return;
        const dialog = make('dialog', 'document-reader room-archive');
        const panel = make('div', 'document-reader-panel');
        const header = make('header', 'document-reader-head');
        const title = make('h2', 'document-reader-title document-reader-identity', tr('history.archive.title', 'Incomplete chat archive'));
        title.id = 'main-archive-title';
        title.tabIndex = -1;
        dialog.setAttribute('aria-labelledby', title.id);
        const description = make('p', 'document-reader-notice', tr('history.archive.description',
            'Read-only. This shows only safely identified saved messages. Historical rooms are not active projects.'));
        description.id = 'main-archive-description';
        dialog.setAttribute('aria-describedby', description.id);
        const closeButton = control(tr('history.archive.close', 'Close archive'));
        closeButton.classList.add('document-reader-close');
        const body = make('div', 'document-reader-body');
        body.tabIndex = 0;
        body.setAttribute('role', 'region');
        body.setAttribute('aria-label', tr('history.archive.words', 'Saved messages'));
        const roomSection = make('div', 'room-archive-rooms');
        roomSection.hidden = true;
        const roomPicker = make('label', 'ui-field room-archive-picker');
        const roomLabel = make('span', '', tr('history.archive.room', 'Saved room'));
        const roomSelect = make('select', 'ui-control');
        roomPicker.hidden = true;
        roomPicker.append(roomLabel, roomSelect);
        const roomLimits = make('p', 'ui-field-help room-archive-room-limits');
        roomLimits.id = 'main-archive-room-limits';
        roomLimits.hidden = true;
        roomSection.append(roomPicker, roomLimits);
        const status = make('p', 'room-archive-status');
        status.setAttribute('role', 'status');
        const rows = make('div', 'document-reader-markdown');
        rows.setAttribute('data-i18n-authored', '');
        const newest = control(tr('history.archive.newest', 'Newest saved messages'));
        const more = control(tr('history.archive.older', 'Older saved messages'));
        const retry = control(tr('history.archive.retry', 'Retry archive page'));
        const controls = make('div', 'document-reader-actions room-archive-actions');
        controls.hidden = true;
        controls.append(newest, more, retry);
        header.append(title, closeButton);
        body.append(roomSection, status, rows, controls);
        panel.append(header, description, body);
        dialog.append(panel);
        doc.body.append(dialog);
        const current = active = { dialog, request: null };
        dialog.addEventListener('close', () => finish(current), { once: true });
        closeButton.addEventListener('click', close);
        let selected = 'main';
        newest.addEventListener('click', () => void load(selected, null, body));
        roomSelect.addEventListener('change', () => void load(roomSelect.value, null, roomSelect));
        dialog.showModal();
        title.focus();

        async function load(room, before, nextFocus = null) {
            if (active !== current || current.request) return;
            if (room !== selected) rows.replaceChildren();
            selected = room;
            const request = current.request = new AbortController();
            body.setAttribute('aria-busy', 'true');
            status.textContent = tr('history.archive.loading', 'Reading saved messages…');
            roomSelect.disabled = true;
            newest.hidden = more.hidden = retry.hidden = controls.hidden = true;
            try {
                const page = await fetchPage({ room, before, signal: request.signal });
                if (active !== current || request.signal.aborted) return;
                if (page?.state === 'not_needed') {
                    // Retry the ordinary consumer. Never land archive rows there.
                    button.hidden = true;
                    finish(current);
                    void retryHistory();
                    return;
                }
                if (page?.state !== 'available' || page.room !== room || !Array.isArray(page.rooms)
                        || !Array.isArray(page.messages)) throw new TypeError('Invalid archive page');
                const historical = make('optgroup');
                historical.label = tr('history.archive.historical', 'Historical rooms');
                roomSelect.replaceChildren();
                for (const entry of page.rooms) {
                    const option = make('option', '', entry.room === 'main'
                        ? tr('history.archive.main', 'Main') : entry.name);
                    option.value = entry.room;
                    if (entry.room !== 'main') option.setAttribute('data-i18n-authored', '');
                    (entry.room === 'main' ? roomSelect : historical).append(option);
                }
                const limits = Array.isArray(page.limits) ? page.limits : [];
                const roomNotes = [];
                if (limits.includes('bindings_unavailable')) {
                    roomNotes.push(tr('history.archive.bindings_unavailable',
                        'Task bindings could not be read; some saved rooms and task-linked replies are unavailable.'));
                }
                if (limits.includes('rooms_withheld_unverified')) {
                    roomNotes.push(tr('history.archive.rooms_withheld_unverified',
                        'Some saved rooms could not be verified and were withheld.'));
                }
                roomLimits.textContent = roomNotes.join(' ');
                roomLimits.hidden = !roomNotes.length;
                if (roomNotes.length) roomSelect.setAttribute('aria-describedby', roomLimits.id);
                else roomSelect.removeAttribute('aria-describedby');
                roomPicker.hidden = !historical.childElementCount;
                if (!roomPicker.hidden) roomSelect.append(historical);
                roomSection.hidden = roomPicker.hidden && roomLimits.hidden;
                roomSelect.value = room;
                const messages = page.messages.map(row => {
                    const item = make('section');
                    const author = row.role === 'user' ? tr('history.archive.owner', 'You')
                        : row.role === 'assistant' ? tr('history.archive.agent', 'Ouroboros')
                            : row.role === 'system' ? tr('history.archive.system', 'System') : '';
                    if (row.ts || author) {
                        const meta = make('p', 'document-reader-meta', [author, row.ts].filter(Boolean).join(' · '));
                        meta.setAttribute('data-i18n-authored', '');
                        item.append(meta);
                    }
                    const text = make('p', 'room-archive-text', row.text);
                    text.setAttribute('data-i18n-authored', '');
                    item.append(text);
                    return item;
                });
                rows.replaceChildren(...messages);
                const details = [];
                if (!messages.length) details.push(tr('history.archive.empty', 'No safely attributable messages on this page.'));
                if (limits.includes('rows_omitted')) details.push(tr('history.archive.omitted', 'Some stored rows could not be shown.'));
                if (limits.includes('importing')) details.push(tr('history.archive.importing', 'Older saved words are still being imported.'));
                status.textContent = details.join(' ');
                newest.hidden = !before;
                more.hidden = !(page.has_more && page.next_cursor);
                controls.hidden = newest.hidden && more.hidden && retry.hidden;
                more.onclick = more.hidden ? null : () => void load(room, page.next_cursor, body);
            } catch (error) {
                if (active !== current || request.signal.aborted) return;
                const reason = error?.body?.reason_code;
                status.textContent = reason === 'migrating' ? tr('history.archive.importing', 'Older saved words are still being imported.')
                    : reason === 'archive_cursor_changed' ? tr('history.archive.changed', 'Saved history changed. Start again from the newest messages.')
                        : reason === 'archive_room_unknown' ? tr('history.archive.room_unknown', 'This saved room can no longer be identified.')
                        : tr('history.archive.failed', 'This archive page could not be loaded.');
                rows.replaceChildren();
                newest.hidden = !before;
                retry.hidden = reason === 'archive_cursor_changed' && !!before;
                controls.hidden = newest.hidden && more.hidden && retry.hidden;
                retry.onclick = () => void load(room, before, body);
            } finally {
                if (active === current && current.request === request) {
                    current.request = null;
                    body.setAttribute('aria-busy', 'false');
                    roomSelect.disabled = false;
                    nextFocus?.focus();
                }
            }
        }

        void load('main', null);
    }

    button.addEventListener('click', open);
    return {
        observeFailure(reason) {
            if (reason === unavailable) {
                syncButtonLabel();
                button.hidden = false;
            }
        },
        clear() {
            button.hidden = true;
            close();
        },
        destroy() {
            win?.removeEventListener('ouro:language-changed', syncButtonLabel);
            close();
            button.remove();
        },
    };
}
