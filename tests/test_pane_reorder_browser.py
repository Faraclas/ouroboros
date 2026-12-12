"""Real-browser drag-and-drop reordering for side-by-side project panes."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.test_subscription_setup_browser import subscription_ui as subscription_ui  # noqa: F401

pytestmark = [pytest.mark.ui_browser, pytest.mark.serial]


def _open_beside(page, project_id: str) -> None:
    row = page.locator(f'.nav-project-row[data-project-id="{project_id}"]')
    row.wait_for(timeout=15_000)
    row.click(button="right")
    page.get_by_role("menuitem", name="Open beside", exact=True).click()
    page.locator(f'.viper-room-pane[data-pane-project="{project_id}"]:not([hidden])').wait_for(timeout=15_000)


def _pane_lefts(page) -> dict[str, float]:
    return page.evaluate(
        """() => {
            const out = { main: document.getElementById('content').getBoundingClientRect().left };
            for (const pane of document.querySelectorAll('.viper-room-pane:not([hidden])')) {
                out[pane.dataset.paneProject] = pane.getBoundingClientRect().left;
            }
            return out;
        }"""
    )


def test_drag_and_drop_reorders_project_panes_and_keeps_main_left(subscription_ui, tmp_path):  # noqa: F811
    ui = subscription_ui
    shot_dir = Path(os.environ.get("OUROBOROS_PANE_REORDER_SHOT_DIR") or str(tmp_path))
    shot_dir.mkdir(parents=True, exist_ok=True)
    projects = [
        {"id": "pane-alpha", "name": "Alpha Room", "chat_id": 101, "lifecycle": "active", "working_dir": "/tmp/alpha"},
        {"id": "pane-beta", "name": "Beta Room", "chat_id": 102, "lifecycle": "active", "working_dir": "/tmp/beta"},
    ]

    page = ui["new_page"](viewport={"width": 2200, "height": 1000}, color_scheme="dark")
    page.add_init_script("localStorage.setItem('ouroboros.theme', 'dark');")

    def handle_state(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "supervisor_ready": True,
                "runtime_mode": "pro",
                "context_mode": "max",
                "subagents_mode": "auto",
                "subagents_availability": "available",
                "effort_range": {"min": "low", "recommended": "medium", "max": "high"},
                "primary_model": {"provider": "openai-compatible", "model": "gemini-4-neon"},
                "projects": projects,
                "works": [],
                "works_complete": True,
                "rooms": {"1": {"activity": "idle", "works": []}},
            }),
        )

    def handle_project_history(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"messages": [], "has_more": False}),
        )

    page.route("**/api/state**", handle_state)
    page.route("**/api/projects/*/history**", handle_project_history)

    page.goto(f"{ui['url']}/", wait_until="domcontentloaded", timeout=30_000)
    _open_beside(page, "pane-alpha")
    _open_beside(page, "pane-beta")

    initial = _pane_lefts(page)
    assert initial["main"] < initial["pane-alpha"] < initial["pane-beta"]

    # Drag Beta's title bar left onto Alpha's left half -> [main, beta, alpha].
    beta_title = page.locator("#viper-title-pane-beta")
    alpha_box = page.locator('.viper-room-pane[data-pane-project="pane-alpha"]').bounding_box()
    beta_box = beta_title.bounding_box()
    assert alpha_box and beta_box

    start_x = beta_box["x"] + beta_box["width"] / 2
    start_y = beta_box["y"] + beta_box["height"] / 2
    drop_x = alpha_box["x"] + 60

    page.mouse.move(start_x, start_y)
    page.mouse.down()
    page.mouse.move(drop_x, start_y, steps=8)
    assert page.locator(".viper-pane-drop-indicator").is_visible(), "drop indicator should be visible during drag"
    page.screenshot(path=str(shot_dir / "dragging.png"))
    page.mouse.up()

    reordered = _pane_lefts(page)
    assert reordered["main"] < reordered["pane-beta"] < reordered["pane-alpha"]
    page.screenshot(path=str(shot_dir / "reordered.png"))

    # Drag Alpha's title bar far left over Main Chat -> Main Chat stays leftmost.
    alpha_title_box = page.locator("#viper-title-pane-alpha").bounding_box()
    main_box = page.locator("#content").bounding_box()
    assert alpha_title_box and main_box

    ax = alpha_title_box["x"] + alpha_title_box["width"] / 2
    ay = alpha_title_box["y"] + alpha_title_box["height"] / 2
    page.mouse.move(ax, ay)
    page.mouse.down()
    page.mouse.move(main_box["x"] + 80, ay, steps=8)
    page.mouse.up()

    after_main_attempt = _pane_lefts(page)
    assert after_main_attempt["main"] < after_main_attempt["pane-alpha"] < after_main_attempt["pane-beta"]

    # Close button on header still closes normally without dragging.
    page.locator('.viper-room-pane[data-pane-project="pane-beta"] [data-pane-close]').click()
    page.wait_for_function(
        '() => !document.querySelector(\'.viper-room-pane[data-pane-project="pane-beta"]:not([hidden])\')',
        timeout=10_000,
    )
