"""Browser tests for state-aware manual compaction in the Context capsule hint (Option A)."""

from __future__ import annotations

import json
import os
import pathlib

import pytest

from tests.test_subscription_setup_browser import subscription_ui as subscription_ui  # noqa: F401

pytestmark = [pytest.mark.ui_browser, pytest.mark.serial]


@pytest.mark.parametrize("theme,viewport", [
    ("dark", {"width": 1360, "height": 900}),
    ("light", {"width": 390, "height": 844}),
])
def test_context_capsule_hint_manual_compaction_browser(subscription_ui, theme, viewport):  # noqa: F811
    ui = subscription_ui
    shot_dir = os.environ.get("OUROBOROS_COMPACT_SHOT_DIR", "")
    compact_calls = []
    room_activity = {"value": "idle"}

    page = ui["new_page"](viewport=viewport, color_scheme=theme)
    page.add_init_script(f"localStorage.setItem('ouroboros.theme', {json.dumps(theme)});")

    def handle_state(route):
        data = {
            "supervisor_ready": True,
            "runtime_mode": "pro",
            "context_mode": "max",
            "subagents_mode": "auto",
            "subagents_availability": "available",
            "effort_range": {"min": "low", "recommended": "medium", "max": "high"},
            "primary_model": {"provider": "openai-compatible", "model": "gemini-4-neon"},
            "projects": [],
            "works": [],
            "works_complete": True,
            "rooms": {"1": {"activity": room_activity["value"], "works": []}},
        }
        route.fulfill(status=200, content_type="application/json", body=json.dumps(data))

    def handle_compact(route):
        body = route.request.post_data_json or {}
        compact_calls.append(body)
        if room_activity["value"] == "working":
            payload = {
                "ok": True,
                "action": "nudged_running_task",
                "project_id": "",
                "chat_id": 1,
                "task_id": "run1234567890abc",
                "message": "Compaction requested for the running task (will fold at next tool boundary).",
            }
        else:
            payload = {
                "ok": True,
                "action": "started_room_compaction",
                "project_id": "",
                "chat_id": 1,
                "task_id": "cmp1234567890abc",
                "message": "Started room memory compaction.",
            }
        route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

    page.route("**/api/state*", handle_state)
    page.route("**/api/owner/compact-context", handle_compact)

    page.goto(ui["url"] + "/", wait_until="domcontentloaded", timeout=30_000)
    page.wait_for_selector("#page-chat .chat-context-mode .chat-capsule-head", timeout=30_000)
    page.wait_for_timeout(400)

    # Open Context capsule via click (pins it open).
    page.locator("#page-chat .chat-context-mode .chat-capsule-head").click()
    hint = page.locator("#page-chat .chat-context-mode .ui-hint")
    hint.wait_for(state="visible", timeout=5_000)

    action_btn = hint.locator(".ui-hint-action")
    assert action_btn.is_visible()
    assert action_btn.inner_text().strip() == "Compact room memory"

    # Verify hint sits inside viewport without clipping or horizontal overflow.
    geom = page.evaluate("""() => {
        const h = document.querySelector('#page-chat .chat-context-mode .ui-hint');
        const b = h.getBoundingClientRect();
        const btn = h.querySelector('.ui-hint-action').getBoundingClientRect();
        return {
            left: b.left, right: b.right, top: b.top, bottom: b.bottom,
            vw: window.innerWidth, vh: window.innerHeight,
            btnW: btn.width, btnH: btn.height,
            overflowX: document.documentElement.scrollWidth > window.innerWidth + 1,
        };
    }""")
    assert geom["left"] >= 0 and geom["right"] <= geom["vw"] + 1, geom
    assert geom["top"] >= 0 and geom["bottom"] <= geom["vh"] + 1, geom
    assert geom["btnW"] > 40 and geom["btnH"] >= 14, geom
    assert not geom["overflowX"], geom

    if shot_dir:
        pathlib.Path(shot_dir).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(pathlib.Path(shot_dir) / f"context-compact-{theme}-{viewport['width']}.png"))

    # Click "Compact room memory" -> POST /api/owner/compact-context -> feedback shown in hint rule.
    action_btn.click()
    page.wait_for_function(
        "() => (document.querySelector('#page-chat .chat-context-mode .ui-hint-rule')?.textContent || '').includes('Started room memory compaction.')",
        timeout=5_000,
    )
    assert len(compact_calls) == 1

    # Switch room state to working and refresh -> button label updates to "Compact running task".
    room_activity["value"] = "working"
    action_btn.click()
    page.wait_for_function(
        "() => document.querySelector('#page-chat .chat-context-mode .ui-hint-action')?.textContent?.trim() === 'Compact running task'",
        timeout=5_000,
    )
    assert len(compact_calls) == 2
