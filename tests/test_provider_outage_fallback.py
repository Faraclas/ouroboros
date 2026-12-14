"""Regression tests for GitHub Copilot -> Azure Foundry cross-provider outage fallback."""

from __future__ import annotations

import pathlib
import queue
from types import SimpleNamespace

import httpx
import pytest

from ouroboros import config, fallback_cooldown, loop, loop_llm_call, loop_model_call
from ouroboros.tools.registry import ToolRegistry
from ouroboros.tools.tool_context import ToolContext

CHAIN = (
    "openai-compatible::claude-opus-5.5, "
    "openai-compatible::gemini-4-neon, "
    "openai-compatible::claude-sonnet-5.5, "
    "anthropic@azure-anthropic::claude-opus-5-5, "
    "openai-compatible@azure-openai::gpt-6.2-astra-2"
)


class _HttpErr(Exception):
    def __init__(self, msg: str, status_code: int) -> None:
        super().__init__(msg)
        self.status_code = status_code


def _patch_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    orig = config.runtime_setting

    def _fake(key: str, default: str = "") -> str:
        if key == "OUROBOROS_MODEL_FALLBACKS":
            return CHAIN
        if key == "USE_LOCAL_FALLBACK":
            return ""
        if key == "OUROBOROS_FALLBACK_COOLDOWN_ENABLED":
            return "1"
        if key == "OUROBOROS_FALLBACK_ATTEMPTS_PER_MODEL":
            return "1"
        return orig(key, default)

    monkeypatch.setattr("ouroboros.model_slots.runtime_setting", _fake)
    monkeypatch.setattr("ouroboros.fallback_cooldown.runtime_setting", _fake)
    monkeypatch.setattr("ouroboros.loop_model_call.runtime_setting", _fake)


def test_fallback_chain_preserves_named_azure_connections(monkeypatch: pytest.MonkeyPatch):
    _patch_chain(monkeypatch)
    targets = config.fallback_candidate_targets(preserve_slots=True)
    assert [t.model_id for t in targets] == [m.strip() for m in CHAIN.split(",")]


@pytest.mark.parametrize("status_code", [500, 502, 503, 504, 429, 408])
def test_outage_http_statuses_classify_as_transient(status_code: int):
    cls = loop_llm_call.classify_llm_exception(_HttpErr(f"HTTP {status_code}", status_code))
    assert cls.kind == "provider_transient"
    assert cls.retry_same_request is True


def test_pre_dispatch_connect_error_classifies_as_transport_unavailable():
    exc = httpx.ConnectError("Connection refused")
    exc.physical_attempt_capture = SimpleNamespace(
        attempt_id="att-connect-1",
        provider="openai-compatible",
        model="gemini-4-hydrogen",
        state="released",
        route_is_loopback=False,
    )
    cls = loop_llm_call.classify_llm_exception(exc)
    assert cls.kind == "transport_unavailable"
    assert cls.retry_same_request is True


@pytest.mark.parametrize(
    ("initial_kind", "failing_prefixes", "expected_winner"),
    [
        ("provider_transient", ("openai-compatible::",), "anthropic@azure-anthropic::claude-opus-5-5"),
        (
            "provider_transient",
            ("openai-compatible::", "anthropic@azure-anthropic::"),
            "openai-compatible@azure-openai::gpt-6.2-astra-2",
        ),
        ("rate_limit", ("openai-compatible::",), "anthropic@azure-anthropic::claude-opus-5-5"),
        ("transport_unavailable", ("openai-compatible::",), "anthropic@azure-anthropic::claude-opus-5-5"),
        ("provider_outcome_unknown", ("openai-compatible::",), "anthropic@azure-anthropic::claude-opus-5-5"),
    ],
)
def test_copilot_outage_fails_over_to_azure_foundry_cross_family(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    initial_kind: str,
    failing_prefixes: tuple[str, ...],
    expected_winner: str,
):
    _patch_chain(monkeypatch)
    fallback_cooldown.reset_for_tests()
    calls: list[tuple[str, int | None]] = []

    def _fake_call(cctx):
        calls.append((cctx.active_model, cctx.attempt_cap))
        if any(cctx.active_model.startswith(prefix) for prefix in failing_prefixes):
            cctx.accumulated_usage["_last_llm_error_kind"] = initial_kind
            cctx.accumulated_usage["_last_llm_error"] = f"simulated {initial_kind}"
            if initial_kind == "provider_outcome_unknown":
                cctx.accumulated_usage["_pending_transport_outcome"] = {
                    "physical_attempt_id": "att-prev",
                    "outcome": "unknown",
                }
            return None, 0.0, cctx.active_context_mode
        cctx.accumulated_usage.pop("_pending_transport_outcome", None)
        return {"role": "assistant", "content": f"ok:{cctx.active_model}"}, 0.0, cctx.active_context_mode

    monkeypatch.setattr(loop, "_call_round_model", _fake_call)
    monkeypatch.setattr(loop, "_rebind_context_fit_plan", lambda plan, *a, **kw: (plan, kw.get("start_mode", "max")))

    (tmp_path / "logs").mkdir()
    tctx = ToolContext(repo_dir=tmp_path, drive_root=tmp_path, task_id="t-outage")
    tctx.primary_route = {"model": "openai-compatible::gemini-4-hydrogen", "role": "main", "use_local": False}
    tools = ToolRegistry(repo_dir=tmp_path, drive_root=tmp_path)
    tools._ctx = tctx
    usage = {"_last_llm_error_kind": initial_kind, "_last_llm_error": f"simulated {initial_kind}"}
    if initial_kind == "provider_outcome_unknown":
        usage["_pending_transport_outcome"] = {"physical_attempt_id": "att-0", "outcome": "unknown"}

    msgs = [
        {"role": "user", "content": "hello"},
        {
            "role": "assistant",
            "content": "step 1",
            "_copilot_native_output": {"sig": "copilot-only"},
            "nativeContinuation": {"id": "cont-1"},
        },
        {"role": "user", "content": "step 2"},
    ]
    lctx = loop_model_call._RoundModelCallContext(
        llm=None,
        messages=msgs,
        tools=tools,
        context_fit_plan=None,
        active_model="openai-compatible::gemini-4-hydrogen",
        tool_schemas=[],
        active_effort="medium",
        max_retries=3,
        drive_logs=tmp_path / "logs",
        task_id="t-outage",
        round_idx=2,
        event_queue=queue.Queue(),
        accumulated_usage=usage,
        task_type="task",
        active_use_local=False,
        active_context_mode="max",
        drive_root=tmp_path,
    )

    msg, winner, _use_local, _plan, _mode, episode = loop_model_call._recover_failed_round(
        lctx,
        tools,
        None,
        None,
        context_fit_plan=None,
        active_context_mode="max",
        emit_progress=lambda *_a, **_kw: None,
    )
    assert msg is not None
    assert winner == expected_winner
    assert episode is None
    assert all(cap == 1 for _m, cap in calls)
    assert "_copilot_native_output" not in msgs[1]
    assert "nativeContinuation" not in msgs[1]
    if initial_kind in ("provider_transient", "rate_limit"):
        assert fallback_cooldown.is_cooling_down("openai-compatible::gemini-4-hydrogen", False, "")
        assert fallback_cooldown.is_cooling_down("openai-compatible::claude-opus-5.5", False, "")
    if initial_kind == "provider_outcome_unknown":
        assert any("[Transport recovery]" in str(m.get("content", "")) for m in msgs)
    fallback_cooldown.reset_for_tests()
