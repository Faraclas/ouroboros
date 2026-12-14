"""Offline unit tests for scripts/provider_acceptance_check.py (zero paid calls)."""

from __future__ import annotations

import importlib.util
import json
import pathlib
from types import SimpleNamespace

import pytest

SCRIPT_PATH = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "provider_acceptance_check.py"
_SPEC = importlib.util.spec_from_file_location("provider_acceptance_check", SCRIPT_PATH)
assert _SPEC and _SPEC.loader
pac = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(pac)


SAMPLE_CATALOG = {
    "items": [
        {
            "provider_id": "openai-compatible",
            "source": "github-copilot",
            "provider_label": "github-copilot",
            "value": "openai-compatible::gemini-4-hydrogen",
        },
        {
            "provider_id": "openai-compatible@azure-openai",
            "source": "azure-openai",
            "provider_label": "azure-openai",
            "value": "openai-compatible@azure-openai::gpt-6.2-astra-2",
        },
        {
            "provider_id": "anthropic@azure-anthropic",
            "source": "azure-anthropic",
            "provider_label": "azure-anthropic",
            "value": "anthropic@azure-anthropic::claude-opus-5-5",
        },
    ],
    "decision_models": [
        {
            "provider_id": "openai-compatible",
            "source": "github-copilot",
            "provider_label": "github-copilot",
            "value": "openai-compatible::gpt-6-luna-decisions",
            "modality": "decisions",
            "decision_protocol": "openai_decisions",
        },
        {
            "provider_id": "openai-compatible@azure-openai",
            "source": "azure-openai",
            "provider_label": "azure-openai",
            "value": "openai-compatible@azure-openai::decision-1-1",
            "modality": "decisions",
            "decision_protocol": "systemone",
        },
    ],
    "errors": [],
}


def _fake_resolve(route: str) -> dict:
    if route.startswith("anthropic@azure-anthropic::"):
        return {
            "provider": "anthropic",
            "connection": "azure-anthropic",
            "base_url": "https://example.services.ai.azure.com/anthropic/v1",
            "resolved_model": route.split("::", 1)[1],
        }
    if route.startswith("openai-compatible@azure-openai::"):
        return {
            "provider": "openai-compatible",
            "connection": "azure-openai",
            "base_url": "https://example.openai.azure.com/openai/v1",
            "resolved_model": route.split("::", 1)[1],
        }
    return {
        "provider": "openai-compatible",
        "connection": "",
        "base_url": "https://api.business.githubcopilot.com",
        "resolved_model": route.split("::", 1)[1],
    }


def test_select_targets_defaults_to_named_connections():
    selected = pac.select_targets(SAMPLE_CATALOG)
    assert [(t["route"], t["modality"]) for t in selected] == [
        ("openai-compatible@azure-openai::gpt-6.2-astra-2", "chat"),
        ("anthropic@azure-anthropic::claude-opus-5-5", "chat"),
        ("openai-compatible@azure-openai::decision-1-1", "decisions"),
    ]


def test_select_targets_filters_connection_modality_and_all():
    anth = pac.select_targets(SAMPLE_CATALOG, connections=["azure-anthropic"])
    assert [t["route"] for t in anth] == ["anthropic@azure-anthropic::claude-opus-5-5"]

    dec_all = pac.select_targets(SAMPLE_CATALOG, modality="decisions", include_all=True)
    assert [t["route"] for t in dec_all] == [
        "openai-compatible::gpt-6-luna-decisions",
        "openai-compatible@azure-openai::decision-1-1",
    ]


def test_dry_run_classifies_wires_without_paid_calls():
    report = pac.run_acceptance(
        SAMPLE_CATALOG,
        live=False,
        resolve_fn=_fake_resolve,
        uses_responses_fn=lambda base, model: "azure.com" in base and model.startswith("gpt-6"),
        limit_status_fn=lambda _t: "cold_estimate",
    )
    assert report["mode"] == "dry_run"
    assert report["passed"] is True
    wires = {(r["route"], r["modality"]): r["wire"] for r in report["targets"]}
    assert wires[("openai-compatible@azure-openai::gpt-6.2-astra-2", "chat")] == "openai/responses"
    assert wires[("anthropic@azure-anthropic::claude-opus-5-5", "chat")] == "anthropic/messages"
    assert wires[("openai-compatible@azure-openai::decision-1-1", "decisions")] == "decisions/systemone"
    table = pac.format_table(report)
    assert "openai/responses" in table
    assert "anthropic/messages" in table


def test_catalog_errors_fail_report():
    bad = {**SAMPLE_CATALOG, "errors": [{"provider_id": "azure-openai", "error": "401 Unauthorized"}]}
    report = pac.run_acceptance(
        bad,
        live=False,
        resolve_fn=_fake_resolve,
        uses_responses_fn=lambda _b, _m: False,
        limit_status_fn=lambda _t: "cold_estimate",
    )
    assert report["passed"] is False
    assert "401 Unauthorized" in pac.format_table(report)


def test_live_checks_pass_across_openai_anthropic_and_decisions():
    def fake_chat(**kwargs):
        if kwargs.get("response_format"):
            return {"content": json.dumps({"status": "ok"})}, {"prompt_tokens": 10, "completion_tokens": 5}
        msgs = kwargs.get("messages") or []
        if any(isinstance(m.get("content"), list) for m in msgs):
            return {"content": "Red"}, {"prompt_tokens": 20, "completion_tokens": 2}
        return {"content": "OK"}, {"prompt_tokens": 15, "completion_tokens": 3, "ledger_attempt_ids": ["att-1"]}

    def fake_decide(model, state, questions, **_kw):
        if "blue folder" in state:
            return SimpleNamespace(
                ok=True, label="cannot_tell", confidence=0.95, abstained=True, refused=False,
                error_class="", status_code=200, latency_ms=110.0, attempt_id="dec-2",
            )
        return SimpleNamespace(
            ok=True, label="engineering", confidence=0.98, abstained=False, refused=False,
            error_class="", status_code=200, latency_ms=120.0, attempt_id="dec-1",
        )

    report = pac.run_acceptance(
        SAMPLE_CATALOG,
        live=True,
        resolve_fn=_fake_resolve,
        uses_responses_fn=lambda base, model: "azure.com" in base and model.startswith("gpt-6"),
        limit_status_fn=lambda _t: "cold_estimate",
        chat_fn=fake_chat,
        decide_fn=fake_decide,
    )
    assert report["passed"] is True
    by_route = {r["route"]: r for r in report["targets"]}
    assert by_route["openai-compatible@azure-openai::gpt-6.2-astra-2"]["passed_checks"] == 4
    assert by_route["anthropic@azure-anthropic::claude-opus-5-5"]["passed_checks"] == 3
    assert by_route["anthropic@azure-anthropic::claude-opus-5-5"]["not_applicable_checks"] == 1
    assert by_route["openai-compatible@azure-openai::decision-1-1"]["passed_checks"] == 2


def test_live_failures_are_captured_and_fail_overall_report():
    def broken_chat(**kwargs):
        if kwargs.get("default_temperature") == 0.2:
            raise RuntimeError("HTTP 400 temperature rejected under thinking")
        return {"content": "not json"}, {"prompt_tokens": 5, "completion_tokens": 2}

    report = pac.run_acceptance(
        SAMPLE_CATALOG,
        connections=["azure-openai"],
        modality="chat",
        live=True,
        resolve_fn=_fake_resolve,
        uses_responses_fn=lambda _b, _m: True,
        limit_status_fn=lambda _t: "cold_estimate",
        chat_fn=broken_chat,
    )
    assert report["passed"] is False
    target = report["targets"][0]
    by_check = {c["name"]: c["status"] for c in target["checks"]}
    assert by_check["chat_tools"] == "pass"
    assert by_check["reviewer_hint"] == "fail"
    assert by_check["json_mode"] == "fail"
    assert by_check["vision"] == "fail"


def test_solid_png_data_url_is_valid_png():
    url = pac.solid_png_data_url(8, 8, (255, 0, 0))
    assert url.startswith("data:image/png;base64,")
    raw = pac.base64.b64decode(url.split(",", 1)[1])
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")


def test_parse_checks_rejects_unknown():
    with pytest.raises(ValueError, match="Unknown check"):
        pac.parse_checks_arg("chat_tools,bogus_check")


def test_explicit_decision_model_uses_foundry_decision_protocol():
    report = pac.run_acceptance(
        {"items": [], "decision_models": [], "errors": []},
        models=[
            "openai-compatible@azure-openai::microsoft-decision-1.1",
            "openai-compatible@azure-openai::decision-1-1",
        ],
        modality="decisions",
        live=False,
        resolve_fn=_fake_resolve,
        uses_responses_fn=lambda _b, _m: False,
        limit_status_fn=lambda _t: "cold_estimate",
    )
    assert report["passed"] is True
    assert report["targets"][0]["wire"] == "decisions/systemone"
    assert report["targets"][1]["wire"] == "decisions/auto"


def test_live_mode_with_zero_applicable_checks_does_not_pass():
    report = pac.run_acceptance(
        SAMPLE_CATALOG,
        connections=["azure-anthropic"],
        modality="chat",
        live=True,
        checks="decide_basic",
        resolve_fn=_fake_resolve,
        uses_responses_fn=lambda _b, _m: False,
        limit_status_fn=lambda _t: "cold_estimate",
        chat_fn=lambda **_kw: ({"content": "OK"}, {}),
        decide_fn=lambda *_a, **_kw: SimpleNamespace(ok=True),
    )
    assert report["passed"] is False
    assert report["targets"][0]["ok"] is False


def test_format_table_surfaces_wire_recovery_actions():
    seen_kwargs: list[dict] = []

    def _chat(**kw):
        seen_kwargs.append(kw)
        return (
            {"content": "OK"},
            {"prompt_tokens": 10, "completion_tokens": 2, "request_wire": {"applied_actions": ["max_tokens->max_completion_tokens"]}},
        )

    report = pac.run_acceptance(
        SAMPLE_CATALOG,
        connections=["azure-openai"],
        modality="chat",
        live=True,
        checks="chat_tools",
        timeout=12.5,
        resolve_fn=_fake_resolve,
        uses_responses_fn=lambda _b, _m: True,
        limit_status_fn=lambda _t: "cold_estimate",
        chat_fn=_chat,
    )
    assert report["passed"] is True
    assert "wire_actions=max_tokens->max_completion_tokens" in pac.format_table(report)
    assert seen_kwargs[0]["timeout"] == 12.5
    assert seen_kwargs[0]["wait_for_resources"] is False


