"""Settings → Models: the Fast decision role offers only decision models and saves through the owner checker transaction."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from tests import test_subscription_role_routes_browser as roles

pytestmark = [pytest.mark.ui_browser, pytest.mark.serial]
subscription_ui = roles.subscription_ui
role_ui = roles.role_ui

DECIDERS = [
    {"value": "openai-compatible@azure-openai::decision-1-1", "id": "decision-1-1", "name": "decision-1-1",
     "label": "Azure OpenAI · decision-1-1", "modality": "decisions", "decision_protocol": "systemone"},
    {"value": "openai-compatible::gpt-6-luna-decisions", "id": "gpt-6-luna-decisions", "name": "gpt-6-luna-decisions",
     "label": "Copilot · gpt-6-luna-decisions", "modality": "decisions", "decision_protocol": "openai_decisions"},
]


@pytest.mark.parametrize("theme,width", [("dark", 1360), ("light", 1360), ("dark", 390), ("light", 390)])
def test_fast_decision_picker_lists_decision_models_and_saves_as_owner(role_ui, theme, width):
    from playwright.sync_api import expect
    ui = role_ui
    roles.configure_mixed(ui)
    ui["fixture"]["catalog"]["decision_models"] = DECIDERS
    owner_posts = []

    def owner(route):
        owner_posts.append(route.request.post_data_json)
        route.fulfill(content_type="application/json", body=json.dumps({"ok": True}))

    page = ui["page"]
    page.route("**/api/owner/safety-model", owner)
    page.add_init_script(f"localStorage.setItem('ouroboros.theme','{theme}')")
    page.set_viewport_size({"width": width, "height": 900})
    with page.expect_response(lambda response: response.url.endswith("/api/model-catalog")):
        roles.open_agents(ui)
    page.wait_for_function("() => !document.querySelector('#btn-refresh-model-catalog').disabled")
    page.locator('[data-settings-tab="models"]').click()
    group = page.locator('[data-model-role-group="fast_decision"]')
    expect(group.locator("h4")).to_have_text("Fast decision")
    field = group.locator("[data-model-role-model]")
    expect(field).to_have_value("")
    expect(field).to_have_attribute("placeholder", "Off — choose a decision model")
    expect(group.locator("[data-model-role-status]")).to_have_text("Off.")
    expect(group.locator("[data-model-role-source] option:checked")).to_have_text("Off")
    assert group.locator("[data-model-local]").count() == 0
    assert group.locator(".model-role-details").count() == 0
    assert "Uses Main" not in group.inner_text()
    group.scroll_into_view_if_needed()
    out = Path(os.environ.get("OUROBOROS_UI_EVIDENCE_DIR") or "/tmp/fast-decision-ui")
    out.mkdir(parents=True, exist_ok=True)
    group.screenshot(path=str(out / f"fast-decision-off-{theme}-{width}.png"))
    field.click()
    options = page.locator(".ui-model-options:not([hidden]) [data-model-value]")
    expect(options).to_have_count(2)
    values = options.evaluate_all("nodes => nodes.map(node => node.dataset.modelValue)")
    assert sorted(values) == sorted(item["value"] for item in DECIDERS), values
    assert page.locator(".ui-model-options:not([hidden])").evaluate("n => n.scrollWidth <= n.clientWidth + 1")
    page.evaluate("async () => { await Promise.all(document.getAnimations().filter(a=>a.effect?.target?.closest?.('.ui-popup')).map(a=>a.finished)); }")
    page.locator(".ui-model-options:not([hidden])").screenshot(path=str(out / f"fast-decision-options-{theme}-{width}.png"))
    options.filter(has_text="decision-1-1").first.click()
    expect(field).to_have_value("decision-1-1")
    source = group.locator("[data-model-role-source]")
    expect(source).to_have_value("api:openai-compatible@azure-openai")
    group.screenshot(path=str(out / f"fast-decision-chosen-{theme}-{width}.png"))
    with page.expect_response("**/api/owner/safety-model"):
        page.locator("#btn-save-settings").click()
    assert owner_posts and owner_posts[-1]["settings"]["OUROBOROS_MODEL_FAST_DECISION"] == DECIDERS[0]["value"]
    generic = [body for path, body in ui["posts"] if path == "/api/settings"]
    assert all("OUROBOROS_MODEL_FAST_DECISION" not in body for body in generic)
