import { hostRowDisplayText } from './host_notice_text.js';

// The compact exception is a projection of a saved host progress row, not narration.
export function recordFallbackNotice(record, msg) {
    if (msg?.task_incident !== 'model_lane_switch') return false;
    const el = record.fallbackNoticeEl;
    if (!el) return false;
    const text = hostRowDisplayText({ ...msg, text: String(msg.content || msg.text || '') }).trim();
    if (!text || record.fallbackNotices.includes(text)) return false;
    record.fallbackNotices.push(text);
    // Keep existing lines and selections intact on replay or another switch.
    const line = el.ownerDocument.createElement('div');
    line.className = 'chat-live-fallback-notice-line';
    line.textContent = text;
    el.appendChild(line);
    el.hidden = false;
    return true;
}

export function clearFallbackNotice(record) {
    record.fallbackNotices = [];
    const el = record.fallbackNoticeEl;
    if (!el) return;
    el.replaceChildren();
    el.hidden = true;
}
