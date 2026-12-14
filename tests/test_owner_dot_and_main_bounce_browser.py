"""Browser checks for:
1. Smooth-pulsing sidebar amber owner-attention dot on an idle Project with an unanswered question
   (and prefers-reduced-motion: reduce).
2. Main Chat bottom-scroll stability (no inputArea height or scrollTop oscillation) when an unanswered
   question is present alongside the populated model/context/effort/subagents capsules across 460-1500px.
"""
from __future__ import annotations

import http.server
import os
import pathlib
import socketserver
import threading

import pytest

pytestmark = [pytest.mark.ui_browser, pytest.mark.serial]
WEB = pathlib.Path(__file__).resolve().parents[1] / "web"

FAKE_WS_SCRIPT = """
window.WebSocket = class FakeWS extends EventTarget {
    constructor() {
        super();
        this.readyState = 1;
        setTimeout(() => {
            this.onopen?.({});
            this.dispatchEvent(new Event('open'));
        }, 10);
    }
    send() {}
    close() { this.readyState = 3; }
};
window.WebSocket.OPEN = 1;
window.WebSocket.CLOSED = 3;
"""


@pytest.fixture(scope="module")
def static_web_url():
    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def translate_path(self, path):
            clean = path.split("?", 1)[0]
            if clean in ("/", "/index.html"):
                return str(WEB / "index.html")
            if clean.startswith("/static/"):
                return str(WEB / clean[len("/static/"):])
            return str(WEB / clean.lstrip("/"))

        def do_GET(self):
            clean = self.path.split("?", 1)[0]
            if clean in ("/onboarding", "/api/onboarding"):
                self.send_response(204)
                self.end_headers()
                return
            if clean.startswith("/api/"):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"{}")
                return
            super().do_GET()

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True

    with Server(("127.0.0.1", 0), Handler) as httpd:
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        yield f"http://127.0.0.1:{port}"
        httpd.shutdown()


def _require_browser():
    if os.environ.get("OUROBOROS_RUN_UI_SMOKE") != "1":
        pytest.skip("Set OUROBOROS_RUN_UI_SMOKE=1 to run the browser flow")
    return pytest.importorskip("playwright.sync_api")


def _state_payload(*, idle_question=True, project_chat_id=94178224):
    q_ptr = {
        "role": "system",
        "system_type": "project_question_pointer",
        "task_id": "done-ask-1",
        "quiz_id": "q-1",
        "quiz_state": "expired_terminal",
        "project_id": "proj-idle-ask",
        "project_name": "Viper Interface",
        "project_chat_id": project_chat_id,
        "chat_id": 1,
        "question": "Should we keep the smooth fade-in/fade-out pulse?",
        "options": ["Yes, smooth pulse", "No, static dot"],
        "wait_for_answer": True,
        "ts": "2026-12-14T17:12:30Z",
        "id": "q-row-1",
    }
    rooms = {}
    if idle_question:
        rooms[str(project_chat_id)] = {
            "activity": "idle",
            "transition": "none",
            "call": "",
            "turn": [{"kind": "question", "task_id": "done-ask-1", "quiz_id": "q-1"}],
            "amber": True,
            "mark": "none",
            "confirmed": True,
            "works": [],
        }
    return {
        "supervisor_ready": True,
        "projects": [
            {"id": "proj-idle-ask", "name": "Viper Interface", "chat_id": project_chat_id,
             "lifecycle": "active", "visible_revision": 0},
            {"id": "proj-quiet", "name": "Quiet Room", "chat_id": 94178225,
             "lifecycle": "active", "visible_revision": 0},
        ],
        "project_chat_ids": [project_chat_id, 94178225],
        "active_chat_activities": [],
        "active_chat_activities_complete": True,
        "current_questions": [q_ptr] if idle_question else [],
        "current_questions_complete": True,
        "current_questions_gaps": [],
        "main_attention": [],
        "main_attention_complete": True,
        "main_attention_gaps": [],
        "works": [],
        "rooms": rooms,
        "work_summary": {"counts": {}, "turn": 0, "confirmed": True},
        "works_complete": True,
        "works_gaps": [],
        "subagents_mode": "auto",
        "primary_model": {"model": "openai-compatible::claude-opus-5.5"},
        "subagents_availability": {"available": True, "enabled_count": 3},
        "context_mode": "low",
        "effort_range": {"min": "low", "recommended": "medium", "max": "high"},
    }, q_ptr


def _history_messages(q_ptr):
    msgs = [
        {
            "role": "assistant" if i % 2 else "user",
            "text": f"Message {i} " + ("hello world " * 10),
            "ts": f"2026-12-14T17:{10 + i:02d}:00Z",
            "id": f"m-{i}",
        }
        for i in range(12)
    ]
    return sorted(msgs + [q_ptr], key=lambda item: item["ts"])


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_sidebar_idle_project_shows_pulsing_amber_dot_and_respects_reduced_motion(static_web_url, tmp_path, engine):
    pw_mod = _require_browser()
    state_body, q_ptr = _state_payload(idle_question=True)
    messages = _history_messages(q_ptr)
    evidence_dir = pathlib.Path(os.environ.get("OUROBOROS_UI_EVIDENCE_DIR") or tmp_path)
    evidence_dir.mkdir(parents=True, exist_ok=True)

    with pw_mod.sync_playwright() as pw:
        launcher = getattr(pw, engine)
        if not pathlib.Path(launcher.executable_path).exists():
            pytest.skip(f"Playwright {engine} binary not installed")
        browser = launcher.launch()
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.add_init_script(FAKE_WS_SCRIPT)
            page.route("**/api/state*", lambda route, _req=None: route.fulfill(json=state_body))
            page.route("**/api/chat/history*", lambda route, _req=None: route.fulfill(
                json={"messages": messages, "has_more": False, "total": len(messages)}))
            page.route("**/api/ui/preferences*", lambda route, _req=None: route.fulfill(
                json={"project_seen_revision": {}, "main_seen_revision": 0}))
            page.goto(static_web_url + "/")
            page.wait_for_selector('#nav-projects-list [data-project-id="proj-idle-ask"]', state="visible", timeout=15000)
            page.wait_for_function(
                "() => document.querySelector('[data-project-id=\"proj-idle-ask\"] .status-mark')?.dataset.hue === 'owner'",
                timeout=10000,
            )

            row_mark = page.locator('[data-project-id="proj-idle-ask"] .status-mark').evaluate("""el => {
                const dot = el.querySelector('i');
                const cs = getComputedStyle(dot);
                const row = el.closest('[data-project-id]');
                return {
                    shape: el.dataset.shape,
                    hue: el.dataset.hue,
                    hidden: el.hidden,
                    animationName: cs.animationName,
                    animationDuration: cs.animationDuration,
                    animationTiming: cs.animationTimingFunction,
                    size: [cs.width, cs.height],
                    title: row.getAttribute('title') || '',
                    ariaLabel: row.getAttribute('aria-label') || '',
                };
            }""")
            assert (row_mark["shape"], row_mark["hue"], row_mark["hidden"]) == ("dot", "owner", False), row_mark
            assert row_mark["animationName"] == "status-mark-owner-pulse", row_mark
            assert row_mark["animationDuration"] == "1.8s", row_mark
            assert row_mark["size"] == ["7px", "7px"], row_mark
            assert "A question waits for your answer" in row_mark["title"], row_mark
            assert "A question waits for your answer" in row_mark["ariaLabel"], row_mark

            # Projects header aggregate also shows the pulsing amber owner mark.
            header_mark = page.locator(".nav-projects-facts .status-mark").evaluate("""el => ({
                shape: el.dataset.shape,
                hue: el.dataset.hue,
                animationName: getComputedStyle(el.querySelector('i')).animationName,
            })""")
            assert header_mark == {"shape": "dot", "hue": "owner", "animationName": "status-mark-owner-pulse"}, header_mark

            # Quiet room stays hidden at rest.
            quiet_hidden = page.locator('[data-project-id="proj-quiet"] .status-mark').evaluate("el => el.hidden")
            assert quiet_hidden is True

            page.screenshot(path=str(evidence_dir / f"sidebar-amber-dot-{engine}.png"))

            # Reduced motion stops the pulse cleanly while keeping the solid amber dot visible.
            page.emulate_media(reduced_motion="reduce")
            reduced_anim = page.locator('[data-project-id="proj-idle-ask"] .status-mark > i').first.evaluate(
                "el => getComputedStyle(el).animationName"
            )
            assert reduced_anim == "none", reduced_anim
            page.close()
        finally:
            browser.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_main_chat_bottom_does_not_oscillate_with_unanswered_question_across_widths(static_web_url, tmp_path, engine):
    pw_mod = _require_browser()
    state_body, q_ptr = _state_payload(idle_question=True)
    messages = _history_messages(q_ptr)
    evidence_dir = pathlib.Path(os.environ.get("OUROBOROS_UI_EVIDENCE_DIR") or tmp_path)
    evidence_dir.mkdir(parents=True, exist_ok=True)

    with pw_mod.sync_playwright() as pw:
        launcher = getattr(pw, engine)
        if not pathlib.Path(launcher.executable_path).exists():
            pytest.skip(f"Playwright {engine} binary not installed")
        browser = launcher.launch()
        try:
            for width in (460, 520, 620, 900, 1200, 1500):
                page = browser.new_page(viewport={"width": width, "height": 800})
                page.add_init_script(FAKE_WS_SCRIPT)
                page.route("**/api/state*", lambda route, _req=None: route.fulfill(json=state_body))
                page.route("**/api/chat/history*", lambda route, _req=None: route.fulfill(
                    json={"messages": messages, "has_more": False, "total": len(messages)}))
                page.route("**/api/ui/preferences*", lambda route, _req=None: route.fulfill(
                    json={"project_seen_revision": {}, "main_seen_revision": 0}))
                page.goto(static_web_url + "/")
                page.wait_for_selector("#chat-input", state="visible", timeout=15000)
                page.wait_for_function(
                    "() => { const p = document.querySelector('.chat-question-nav'); return p && !p.hidden; }",
                    timeout=10000,
                )
                page.wait_for_timeout(350)

                samples = page.evaluate("""() => new Promise(resolve => {
                    const feed = document.getElementById('chat-messages');
                    const inputArea = document.getElementById('chat-input-area');
                    const toolbar = document.querySelector('.chat-toolbar-row');
                    const pill = document.querySelector('.chat-question-nav');
                    const out = [];
                    let n = 0;
                    function step() {
                        out.push({
                            scrollTop: Math.round(feed.scrollTop),
                            inputAreaH: Math.round(inputArea.getBoundingClientRect().height),
                            toolbarH: Math.round(toolbar.getBoundingClientRect().height),
                            pillHidden: pill.hidden,
                        });
                        if (++n < 24) requestAnimationFrame(step);
                        else resolve(out);
                    }
                    requestAnimationFrame(step);
                })""")

                ia_heights = sorted({s["inputAreaH"] for s in samples})
                tb_heights = sorted({s["toolbarH"] for s in samples})
                scroll_tops = sorted({s["scrollTop"] for s in samples})
                assert len(ia_heights) == 1, f"{engine} w={width}: inputArea height oscillated: {ia_heights} ({samples[:6]})"
                assert len(tb_heights) == 1, f"{engine} w={width}: toolbar height oscillated: {tb_heights} ({samples[:6]})"
                assert len(scroll_tops) == 1, f"{engine} w={width}: scrollTop oscillated: {scroll_tops} ({samples[:6]})"
                assert samples[-1]["pillHidden"] is False, f"{engine} w={width}: question nav pill unexpectedly hidden"

                if width in (460, 520, 1200):
                    page.screenshot(path=str(evidence_dir / f"main-chat-stable-{engine}-w{width}.png"))
                page.close()
        finally:
            browser.close()
