"""A fallback's failure cannot release or borrow a previous backend's paid attempt."""
import json
import types
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from ouroboros import net_transport, usage_accounting as ua, usage_ledger as ledger
from ouroboros.tools import search
from tests._usage_store_testing import ledger_rows, request, root as root

pytestmark = pytest.mark.serial


@pytest.mark.parametrize("settlement_fails", [False, True])
def test_empty_completed_search_keeps_paid_liability_on_fallback_error(root, monkeypatch, settlement_fails):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("OUROBOROS_WEBSEARCH_BACKEND", "auto")
    calls = []
    def create(**kwargs):
        calls.append(1)
        return iter([SimpleNamespace(type="response.completed", response=SimpleNamespace(usage=None, output=[]))])
    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    ctx = SimpleNamespace(task_id="child", task_metadata={"root_task_id": "dominant"}, pending_events=[])
    monkeypatch.setattr(search, "_web_search_backend_pin", lambda: "auto")
    monkeypatch.setattr(search, "_resolve_openai_client_settings", lambda: ("synthetic", "https://invalid.example/v1", "openai", "synthetic"))
    monkeypatch.setattr(net_transport, "web_search_openai_client", lambda **k: client)
    monkeypatch.setattr(search, "_responses_search_candidate", lambda *a: (
        None, {}, request(root, provider="openai"), lambda r: None))
    refusal = ledger.UsageLockUnavailable("fallback's own refusal", reason="contention")
    own_capture = SimpleNamespace(attempt_id="fallback-attempt", state="reserved")
    refusal.physical_attempt_capture = own_capture
    def fallback(*args, **kwargs):
        raise refusal
    monkeypatch.setattr(search, "_web_search_openrouter", fallback)
    if settlement_fails:
        monkeypatch.setattr(search, "settle_attempt", fallback)
    with ua.physical_attempt_limit(1):
        with pytest.raises(ledger.UsageLockUnavailable) as error:
            search._web_search(ctx, "synthetic query")
        assert error.value is refusal
        assert error.value.physical_attempt_capture is own_capture
        assert ua._PHYSICAL_LIMIT.get().used == 1
    # One current row per attempt; its revision counts reserve, dispatch, terminal.
    rows = ledger_rows(root)
    assert [(row["state"], row["revision"]) for row in rows] == [
        ("unresolved" if settlement_fails else "settled", 3)]
    assert calls == [1]
    assert ua.usage_projection(root)["accounted_usd"] == 1


def test_fallback_lock_error_keeps_its_own_capture_after_typed_refusal(root, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("OUROBOROS_WEBSEARCH_BACKEND", "auto")
    monkeypatch.setattr(search, "_web_search_backend_pin", lambda: "auto")
    monkeypatch.setattr(search, "_resolve_openai_client_settings", lambda: ("synthetic", "https://invalid.example/v1", "openai", "synthetic"))
    authentication_error = RuntimeError("credentials rejected")
    authentication_error.status_code = 401
    authentication_error.body = {"error": {"type": "authentication_error"}}
    create = Mock(side_effect=authentication_error)
    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    ctx = SimpleNamespace(task_id="child", task_metadata={"root_task_id": "dominant"}, pending_events=[])
    monkeypatch.setattr(net_transport, "web_search_openai_client", lambda **k: client)
    monkeypatch.setattr(search, "_responses_search_candidate", lambda *a: (
        {"provider": "openai"}, {}, request(root, provider="openai"), lambda r: None))
    refusal = ledger.UsageLockUnavailable("fallback's own refusal", reason="contention")
    own_capture = ua.PhysicalAttemptCapture(attempt_id="fallback-attempt", model="stub", provider="openrouter",
                                            state="reserved", candidate_measurement_kind="opaque")
    refusal.physical_attempt_capture = own_capture
    fallback = Mock(side_effect=refusal)
    monkeypatch.setattr(search, "_web_search_openrouter", fallback)
    with ua.physical_attempt_limit(1):
        with pytest.raises(ledger.UsageLockUnavailable) as error:
            search._web_search(ctx, "synthetic query")
        assert error.value is refusal
        assert error.value.physical_attempt_capture is own_capture
        [row] = ledger_rows(root)
        assert row["state"] == "settled" and row["attempt_id"] != own_capture.attempt_id
        assert ua._PHYSICAL_LIMIT.get().claimed_ids == {row["attempt_id"]}
        assert ua._PHYSICAL_LIMIT.get().used == 1
    create.assert_called_once()
    fallback.assert_called_once()
    assert ua.usage_projection(root)["accounted_usd"] == 1


@pytest.mark.parametrize(("work_seen", "input_tokens", "cost", "full_bill", "expected"), [
    (True, 0, 0.0, False, None), (True, 0, 0.125, False, 0.125), (False, 0, 0.0, False, 0.0),
    (True, 0, 0.0, True, 0.0),
    pytest.param(False, 10, 0.0, True, 0.0, id="confirmed-full-zero-with-terminal-tokens"),
    pytest.param(False, 10, 0.0, False, None, id="gateway-zero-with-terminal-tokens"),
])
def test_responses_failure_bills_zero_only_without_contradictory_prior_work(
    root, monkeypatch, work_seen, input_tokens, cost, full_bill, expected,
):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("OUROBOROS_WEBSEARCH_BACKEND", "openai")
    holds = []
    original_reserve = search.reserve_attempt

    def reserve(req):
        hold = original_reserve(req)
        holds.append(hold)
        return hold

    monkeypatch.setattr(search, "reserve_attempt", reserve)
    terminal = {"status": "failed", "error": {"code": "invalid_request_error", "status_code": 400},
                "usage": {"input_tokens": input_tokens, "output_tokens": 0}}
    if full_bill:
        terminal["total_cost_usd"] = cost
    else:
        terminal["usage"]["cost"] = cost
    events = [SimpleNamespace(type="response.web_search_call.searching")] if work_seen else []
    events.append(SimpleNamespace(type="response.failed", response=types.SimpleNamespace(model_dump=lambda: terminal)))
    create = Mock(return_value=iter(events))
    monkeypatch.setattr(net_transport, "web_search_openai_client", lambda **k: SimpleNamespace(
        responses=SimpleNamespace(create=create)))
    ctx = SimpleNamespace(task_id="child", task_metadata={"root_task_id": "dominant", "budget_drive_root": str(root)},
                          pending_events=[])
    assert "error" in json.loads(search._web_search(ctx, "once"))
    assert create.call_count == len(holds) == 1
    [row] = [row for row in ledger_rows(holds[0].drive_root) if row["attempt_id"] == holds[0].attempt_id]
    assert (row["state"], row["cost_usd"], row["cost_final"]) == ("settled", expected, expected is not None)


def test_r3_openrouter_error_finish_is_not_a_search_summary(monkeypatch):
    from ouroboros import llm

    ctx = SimpleNamespace(task_id="child", task_metadata={"root_task_id": "dominant"}, pending_events=[])
    body = {"choices": [{"message": {"content": "partial"}, "finish_reason": "error"}], "usage": {"cost": 0}}
    monkeypatch.setattr(search, "_search_key", lambda *_args: "test-key")
    monkeypatch.setattr(llm, "openrouter_web_search_server_tool", lambda **_kwargs: body)
    result = json.loads(search._web_search_openrouter(ctx, "once", model="openrouter::test-model"))
    assert result["reason_code"] == "provider_outcome_unknown"
    assert "answer" not in result
    assert (ctx.pending_events[-1]["cost"], ctx.pending_events[-1]["cost_final"]) == (None, False)


_NO_ENDPOINTS = "No endpoints found for vendor/search-model."
_TYPED_404 = {"code": "model_not_found", "type": "invalid_request_error", "message": _NO_ENDPOINTS}


@pytest.mark.parametrize("error,envelope,advances", [
    ({"code": 404, "message": _NO_ENDPOINTS}, {}, False),
    ({"code": 404, "message": _NO_ENDPOINTS, "metadata": {"failed_routing_step": "Filter by Parameters"}}, {}, False),
    ({"code": 404, "message": "No endpoints found matching your data policy."}, {}, False),
    (_TYPED_404, {}, True),
    (_TYPED_404, {"usage": {"cost": 0.25}}, False),
    ({"code": 404, "message": _NO_ENDPOINTS}, {"usage": {"server_tool_use": {"web_search_requests": 1}}}, False),
], ids=["router-number", "router-number-naming-its-routing-step", "router-number-data-policy", "provider-typed",
        "provider-typed-beside-a-charge", "router-number-with-search-work"])
def test_a_404_reaches_another_search_source_only_as_a_typed_refusal_nothing_contradicts(
        monkeypatch, tmp_path, error, envelope, advances):
    from ouroboros import llm

    class NotFoundError(Exception):
        status_code = 404

    failure = NotFoundError(f"Error code: 404 - {{'error': {error}}}")
    failure.body = {"error": dict(error), **envelope}

    def send(**_kwargs):
        req = ua.AttemptRequest(
            model="vendor/search-model", provider="openrouter", prompt_tokens_estimate=1000, max_completion_tokens=100,
            reservation_usd=5.0, drive_root=tmp_path, task_id="task-web", root_task_id="root-web", global_limit_usd=100.0)
        return ua.execute_physical_attempt(req, lambda: (_ for _ in ()).throw(failure))

    ctx = SimpleNamespace(task_id="child", task_metadata={"root_task_id": "dominant", "budget_drive_root": str(tmp_path)},
                          pending_events=[])
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    monkeypatch.delenv("OUROBOROS_WEBSEARCH_BACKEND", raising=False)
    monkeypatch.setattr(llm, "openrouter_web_search_server_tool", send)
    another = MagicMock(return_value=json.dumps({"answer": "another source", "backend": "anthropic_server_tool"}))
    monkeypatch.setattr(search, "_web_search_anthropic", another)
    monkeypatch.setattr(search, "_web_search_ddgs", lambda *_args, **_kwargs: pytest.fail("no scraper leg"))

    result = json.loads(search._web_search(ctx, "one search"))

    [row] = ledger_rows(tmp_path)
    assert result["legs_tried"][0]["ledger_attempt_ids"] == [row["attempt_id"]]
    if not envelope:
        assert (row["state"], row["settle_reason"], row["cost_usd"], row["cost_final"]) == (
            "settled", "pre_routing_rejection", 0, True)
    elif "server_tool_use" in envelope["usage"]:
        assert (row["state"], row.get("cost_usd"), bool(row.get("cost_final"))) == ("unresolved", None, False)
    assert another.called is advances
    if advances:
        assert result["answer"] == "another source" and result["backend"] == "anthropic_server_tool"
        assert [leg["outcome"] for leg in result["legs_tried"]] == ["failed", "succeeded"]
    else:
        assert result["reason_code"] == "provider_outcome_unknown" and result["backend"] == "openrouter_server_tool"
        assert [leg["outcome"] for leg in result["legs_tried"]] == ["provider_outcome_unknown"]


@pytest.mark.parametrize("status,body", [
    (408, None), (429, "gateway unavailable"), (503, {"error": {"code": 503}}),
    (502, {"error": {"type": "server_error"}}),
])
def test_opaque_http_failure_after_dispatch_holds_one_search(monkeypatch, tmp_path, status, body):
    ctx = SimpleNamespace(task_id="child", task_metadata={"root_task_id": "dominant", "budget_drive_root": str(tmp_path)},
                          pending_events=[])
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("OUROBOROS_WEBSEARCH_BACKEND", "auto")
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-fallback")
    monkeypatch.setattr(search, "_web_search_openrouter", lambda *a, **k: pytest.fail("duplicate search"))
    error = RuntimeError("indeterminate upstream reply")
    error.status_code, error.body = status, body
    create = Mock(side_effect=error)
    monkeypatch.setattr(net_transport, "web_search_openai_client", lambda **k: SimpleNamespace(
        responses=SimpleNamespace(create=create)))
    result = json.loads(search._web_search(ctx, "query"))
    create.assert_called_once()
    [row] = ledger_rows(tmp_path)
    [leg] = result["legs_tried"]
    assert row["state"] == "unresolved" and leg["ledger_attempt_ids"] == [row["attempt_id"]]
    assert leg["outcome"] == result["reason_code"] == "provider_outcome_unknown"
