/** Authored external-conversation label, independent of resource identity and room name. */
import { apiClient } from './api_client.js';

export function createConversationSection(project, signal) {
    const root = document.createElement('section'); root.className = 'pm-section';
    const heading = document.createElement('h3'); heading.textContent = 'Discord thread name';
    const note = document.createElement('p'); note.className = 'pm-note';
    note.textContent = 'Created only when needed. Closing deletes the Discord thread. Local cleanup is a separate choice.';
    const label = document.createElement('label'); label.className = 'ui-field'; label.textContent = 'Thread name';
    const input = document.createElement('input'); input.className = 'ui-control'; input.type = 'text'; input.maxLength = 100;
    input.dataset.i18nAuthored = ''; input.dataset.pmConversation = '';
    let saved = project.external_conversation_name || project.name || project.id;
    input.value = saved; label.append(input);
    const actions = document.createElement('div'); actions.className = 'pm-content-actions';
    const status = document.createElement('p'); status.className = 'pm-note'; status.setAttribute('role', 'status');
    const save = document.createElement('button'); save.type = 'button'; save.className = 'btn btn-default'; save.textContent = 'Save thread name';
    const check = document.createElement('button'); check.type = 'button'; check.className = 'btn btn-default'; check.textContent = 'Check saved name';
    let busy = false, unknown = false;
    const paint = () => { input.disabled = busy; save.disabled = busy || unknown || project.lifecycle === 'deleting'; check.disabled = busy; };
    save.addEventListener('click', async () => {
        if (busy || unknown) return;
        if (!input.value.trim() || Array.from(input.value).length > 100) { status.textContent = 'Use a nonempty name of at most 100 characters.'; return; }
        busy = true; paint(); const wanted = input.value;
        try {
            const data = await apiClient.projectUpdate(project.id, { external_conversation_name: wanted, expected_conversation_name: saved }, { signal });
            if (data?.project?.external_conversation_name !== wanted) throw Error('Saved name was not confirmed.');
            saved = wanted; status.textContent = 'Thread name saved.';
        } catch (error) {
            if (signal.aborted) return;
            unknown = true; status.textContent = `${error?.message || error} Your draft is kept. Check the saved name before another save.`;
        } finally { busy = false; if (!signal.aborted) paint(); }
    });
    check.addEventListener('click', async () => {
        if (busy) return; busy = true; paint();
        try {
            const data = await apiClient.projectDetail(project.id, { signal });
            if (typeof data?.project?.external_conversation_name !== 'string') throw Error('Saved name unavailable.');
            saved = data.project.external_conversation_name; unknown = false;
            status.textContent = `Saved name: ${saved}. Your draft is kept; saving replaces this name.`;
        } catch (error) { if (!signal.aborted) status.textContent = error?.message || String(error); }
        finally { busy = false; if (!signal.aborted) paint(); }
    });
    actions.append(save, check); root.append(heading, note, label, actions, status); paint();
    return { root, updateProject(next) { project = next; if (!busy && !unknown && input.value === saved) { saved = next.external_conversation_name || next.name || next.id; input.value = saved; } paint(); } };
}
