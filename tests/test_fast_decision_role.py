"""The Fast decision role: empty is off, it never inherits, and only the owner sets it.

``OUROBOROS_MODEL_FAST_DECISION`` names a zero-prose Decisions-API model for a future Safety
pre-screen. Nothing calls it yet; these tests pin the settings boundary it was added with.
"""
import json

import pytest

from tests.test_safety_owner_paths import settings_client  # noqa: F401  (fixture)
from tests._safety_fixtures import settings_install as install  # noqa: F401  (fixture)

KEY = "OUROBOROS_MODEL_FAST_DECISION"
DECIDER = "openai-compatible@azure-openai::decision-1-1"


def test_empty_fast_decision_is_off_and_inherits_nothing():
    from ouroboros.model_slots import MODEL_ACCOUNTS_KEY, MODEL_ROLE_SETTINGS, model_role_option
    from ouroboros.settings_defaults import SETTINGS_DEFAULTS

    assert SETTINGS_DEFAULTS[KEY] == "" and MODEL_ROLE_SETTINGS["fast_decision"] == KEY
    settings = {"OUROBOROS_MODEL": "m", "OUROBOROS_MODEL_LIGHT": "l", "OUROBOROS_MODEL_SAFETY": "s",
                MODEL_ACCOUNTS_KEY: json.dumps({"main": "a", "light": "b", "safety": "c"})}
    # The Safety Supervisor inherits options along its chain; Fast decision reads only its own.
    assert model_role_option(MODEL_ACCOUNTS_KEY, "safety", settings=settings) == "c"
    assert model_role_option(MODEL_ACCOUNTS_KEY, "fast_decision", settings=settings) == ""


def test_fast_decision_never_becomes_a_chat_route(monkeypatch):
    from ouroboros import route_choice

    monkeypatch.setattr(route_choice, "runtime_setting",
                        lambda key, default="": {KEY: DECIDER, "OUROBOROS_MODEL": "main/model"}.get(key, default))
    assert route_choice.model_role_slot_override({"model_role": "fast_decision"}) is None

    class Ctx:
        task_metadata = {"model_role": "fast_decision"}
        primary_route = None
    assert route_choice.opening_role(Ctx()) == "main"
    assert route_choice.ROLE_LABELS["fast_decision"] == "Fast decision"


def test_install_preset_never_proposes_a_fast_decision_model():
    from ouroboros.subscription_install_presets import compile_model_settings

    proposed = compile_model_settings([{"value": "codex::gpt-x", "is_default": True}], {})
    assert proposed, "the zero-key catalog proposal still fills the chat slots"
    assert proposed.get(KEY, "") == ""


def test_fast_decision_is_part_of_the_owner_controlled_checker_configuration():
    from ouroboros.safety_config import safety_configuration

    assert safety_configuration({}) != safety_configuration({KEY: DECIDER})
    assert safety_configuration({KEY: DECIDER}) != safety_configuration(
        {KEY: DECIDER, "OUROBOROS_MODEL_ACCOUNTS": json.dumps({"fast_decision": "acct"})})


@pytest.mark.parametrize("mode", ["light", "pro"])
def test_generic_save_cannot_set_it_and_the_owner_transaction_can(settings_client, monkeypatch, mode):  # noqa: F811
    from ouroboros import config

    client, path = settings_client
    monkeypatch.setattr(config, "get_runtime_mode", lambda: mode)
    client.post("/api/settings", json={KEY: DECIDER})
    assert json.loads(path.read_text()).get(KEY, "") == ""
    refused = client.post("/api/owner/safety-model", json={"settings": {KEY: 7}})
    assert refused.status_code == 400 and "model string" in refused.json()["error"]
    saved = client.post("/api/owner/safety-model", json={"settings": {KEY: DECIDER}})
    assert saved.status_code == 200, saved.json()
    assert json.loads(path.read_text())[KEY] == DECIDER
    events = [json.loads(line) for line in (path.parent / "logs" / "events.jsonl").read_text().splitlines()]
    assert any(row.get("action") == "safety_model" and KEY in row.get("changed_settings", []) for row in events)
