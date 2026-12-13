"""Regression tests for Azure OpenAI Foundry and compatible /responses routing + effort=none recovery."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import openai
import pytest

from ouroboros import copilot_responses as cr
from ouroboros import net_transport as nt
from ouroboros import request_wire_contract as wire
from ouroboros.llm import LLMClient
from ouroboros.llm_routing import resolve_temperature
from ouroboros.llm_stream import ChatAccumulator


AZURE_BASE = "https://elias-ai-foundry-centralus.openai.azure.com/openai/v1"
GENERIC_BASE = "https://gateway.example.test/v1"

ASTRA_400_MSG = (
    "Function tools with reasoning_effort are not supported for {model} in /v1/chat/completions. "
    "To use function tools, use /v1/responses or set reasoning_effort to 'none'."
)


def _responses_ok(model: str, text: str = "OK", *, tool_call: bool = False, with_reasoning: bool = False) -> dict:
    output = []
    if with_reasoning:
        output.append({
            "id": "rs_azure_1",
            "type": "reasoning",
            "summary": [],
            "encrypted_content": "enc_blob_azure_1",
        })
    if tool_call:
        output.append({
            "id": "fc_1",
            "type": "function_call",
            "status": "completed",
            "call_id": "call_ping_1",
            "name": "ping",
            "arguments": "{}",
        })
    else:
        output.append({
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "phase": "final_answer",
            "content": [{"type": "output_text", "text": text}],
        })
    return {
        "id": "resp_test_1",
        "object": "response",
        "created_at": 1797168000,
        "model": model,
        "status": "completed",
        "output": output,
        "usage": {
            "input_tokens": 42,
            "output_tokens": 7,
            "total_tokens": 49,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 3},
        },
    }


def _responses_sse(body: dict) -> bytes:
    frames = [
        f'event: response.created\ndata: {json.dumps({"type": "response.created", "response": {"id": body["id"], "status": "in_progress"}})}\n\n',
        f'event: response.completed\ndata: {json.dumps({"type": "response.completed", "response": body})}\n\n',
    ]
    return "".join(frames).encode("utf-8")


def _sample_tools() -> list[dict]:
    return [{
        "type": "function",
        "function": {
            "name": "ping",
            "description": "Ping test tool",
            "parameters": {"type": "object", "properties": {}},
        },
    }]


def test_endpoint_classification_preserves_direct_openai_and_openrouter(tmp_path, monkeypatch):
    monkeypatch.setattr(wire, "canonical_wire_evidence_root", lambda: tmp_path)
    assert cr.azure_openai_responses_endpoint(AZURE_BASE)
    assert cr.azure_openai_responses_endpoint(f"{AZURE_BASE}/chat/completions")
    assert cr.azure_openai_responses_endpoint("https://res.services.ai.azure.com/openai/v1")
    assert not cr.azure_openai_responses_endpoint("https://res.services.ai.azure.com/anthropic/v1")
    assert not cr.azure_openai_responses_endpoint("https://api.openai.com/v1")
    assert not cr.azure_openai_responses_endpoint("https://openrouter.ai/api/v1")

    for model in ("gpt-6.2-astra-2", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-luna"):
        assert cr.uses_copilot_responses(AZURE_BASE, model)
    assert not cr.uses_copilot_responses(AZURE_BASE, "gpt-4o")
    assert not cr.uses_copilot_responses("https://api.openai.com/v1", "gpt-6.2-astra-2")
    assert not cr.uses_copilot_responses("https://openrouter.ai/api/v1", "gpt-6.2-astra-2")

    # Temperature hint suppression applies to Azure Foundry Responses models too.
    azure_target = {"provider": "openai-compatible", "base_url": AZURE_BASE, "resolved_model": "gpt-6.2-astra-2"}
    assert resolve_temperature(azure_target, None, 0.2) is None
    assert resolve_temperature(azure_target, 0.0, 0.2) == 0.0


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model", ["gpt-6.2-astra-2", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-luna"])
def test_azure_foundry_proactive_responses_preserves_tools_effort_and_cache_key(
    tmp_path, monkeypatch, asynchronous, stream, model,
):
    monkeypatch.setattr(wire, "canonical_wire_evidence_root", lambda: tmp_path)
    hm = nt._openai_httpx_module()
    seen: list[tuple[str, dict]] = []

    def handler(request):
        body = json.loads(request.content.decode("utf-8"))
        seen.append((request.url.path, body))
        native = _responses_ok(model, "Hello from Azure Responses!", with_reasoning=True)
        if stream:
            return hm.Response(200, content=_responses_sse(native), headers={"content-type": "text/event-stream; charset=utf-8"})
        return hm.Response(200, json=native, headers={"content-type": "application/json"})

    transport = hm.MockTransport(handler)
    req = {
        "model": model,
        "messages": [
            {"role": "system", "content": [{"type": "text", "text": "System prompt", "cache_control": {"type": "ephemeral"}}]},
            {"role": "user", "content": "Hello Astra-2!"},
        ],
        "tools": _sample_tools(),
        "reasoning_effort": "medium",
        "max_tokens": 128,
        "prompt_cache_key": "cache-key-azure-1",
        "stream": stream,
    }
    if asynchronous:
        async def run():
            async with nt.attach_remote_client(
                openai.AsyncOpenAI(api_key="test-key", base_url=AZURE_BASE, http_client=hm.AsyncClient(transport=transport), max_retries=0),
                httpx_mod=hm, async_client=True,
            ) as client:
                res = await client.chat.completions.create(**req)
                if stream:
                    chunks = [c.model_dump() async for c in res]
                    acc = ChatAccumulator()
                    for c in chunks:
                        acc.accept("", json.dumps(c))
                    acc.accept("", "[DONE]")
                    return acc.result()
                return res.model_dump()
        result = asyncio.run(run())
    else:
        with nt.attach_remote_client(
            openai.OpenAI(api_key="test-key", base_url=AZURE_BASE, http_client=hm.Client(transport=transport), max_retries=0),
            httpx_mod=hm,
        ) as client:
            res = client.chat.completions.create(**req)
            if stream:
                acc = ChatAccumulator()
                for c in res:
                    acc.accept("", json.dumps(c.model_dump()))
                acc.accept("", "[DONE]")
                result = acc.result()
            else:
                result = res.model_dump()

    assert len(seen) == 1
    path, sent = seen[0]
    assert path == "/openai/v1/responses"
    assert sent["model"] == model
    assert sent["reasoning"] == {"effort": "medium"}
    assert sent["max_output_tokens"] == 128
    assert sent["prompt_cache_key"] == "cache-key-azure-1"
    assert sent["tools"][0]["type"] == "function" and sent["tools"][0]["name"] == "ping"
    # Non-Copilot /responses omits Copilot-only prompt_cache_breakpoint.
    assert "prompt_cache_breakpoint" not in json.dumps(sent)
    assert result["choices"][0]["message"]["content"] == "Hello from Azure Responses!"
    # Proactive routes never create request_wire_compatibility.json.
    assert not (tmp_path / "state" / "request_wire_compatibility.json").exists()


@pytest.mark.parametrize("asynchronous", [False, True])
def test_reactive_responses_switch_learns_and_reuses_for_custom_deployment(
    tmp_path, monkeypatch, asynchronous,
):
    """An arbitrary deployment name redirected from /chat/completions to /responses switches and persists."""
    monkeypatch.setattr(wire, "canonical_wire_evidence_root", lambda: tmp_path)
    wire._RESPONSES_ROUTES_CACHE.clear()
    hm = nt._openai_httpx_module()
    calls: list[tuple[str, dict]] = []
    custom_model = "my-custom-astra-prod"

    def handler(request):
        payload = json.loads(request.content.decode("utf-8"))
        calls.append((request.url.path, payload))
        if request.url.path.endswith("/chat/completions"):
            return hm.Response(400, json={"error": {
                "message": ASTRA_400_MSG.format(model=custom_model),
                "type": "invalid_request_error",
            }})
        assert request.url.path.endswith("/responses")
        return hm.Response(200, json=_responses_ok(custom_model, "Answered via /responses!"))

    transport = hm.MockTransport(handler)
    target = {
        "provider": "openai-compatible",
        "resolved_model": custom_model,
        "usage_model": f"openai-compatible@custom::{custom_model}",
        "base_url": GENERIC_BASE,
        "api_key": "test-key",
        "supports_openrouter_extensions": False,
    }
    llm = LLMClient()
    base_kwargs = {
        "model": custom_model,
        "messages": [{"role": "user", "content": "Hello custom deployment"}],
        "tools": _sample_tools(),
        "reasoning_effort": "medium",
        "max_tokens": 128,
    }

    if asynchronous:
        async def run():
            async with nt.attach_remote_client(
                openai.AsyncOpenAI(api_key="test-key", base_url=GENERIC_BASE, http_client=hm.AsyncClient(transport=transport), max_retries=0),
                httpx_mod=hm, async_client=True,
            ) as client:
                with _wire_scope():
                    resp1 = await llm._create_chat_completion_with_retries_async(client.chat.completions.create, dict(base_kwargs), target)
                    msg1, _ = llm._normalize_remote_response(resp1.model_dump(), target, skip_cost_fetch=True, wire_completion=resp1)
                with _wire_scope():
                    resp2 = await llm._create_chat_completion_with_retries_async(client.chat.completions.create, dict(base_kwargs), target)
                    msg2, _ = llm._normalize_remote_response(resp2.model_dump(), target, skip_cost_fetch=True, wire_completion=resp2)
                return msg1, msg2
        msg1, msg2 = asyncio.run(run())
    else:
        with nt.attach_remote_client(
            openai.OpenAI(api_key="test-key", base_url=GENERIC_BASE, http_client=hm.Client(transport=transport), max_retries=0),
            httpx_mod=hm,
        ) as client:
            with _wire_scope():
                resp1 = llm._create_chat_completion_with_retries(client.chat.completions.create, dict(base_kwargs), target)
                msg1, _ = llm._normalize_remote_response(resp1.model_dump(), target, skip_cost_fetch=True, wire_completion=resp1)
            with _wire_scope():
                resp2 = llm._create_chat_completion_with_retries(client.chat.completions.create, dict(base_kwargs), target)
                msg2, _ = llm._normalize_remote_response(resp2.model_dump(), target, skip_cost_fetch=True, wire_completion=resp2)

    assert msg1["content"] == "Answered via /responses!"
    assert msg2["content"] == "Answered via /responses!"
    # Call 1: attempt 1 -> /chat/completions (400), attempt 2 -> /responses (200).
    # Call 2: attempt 1 -> straight to /responses (0 retries!).
    assert [p for p, _ in calls] == ["/v1/chat/completions", "/v1/responses", "/v1/responses"]
    assert calls[1][1]["reasoning"] == {"effort": "medium"}
    assert calls[2][1]["reasoning"] == {"effort": "medium"}
    stored = json.loads((tmp_path / "state" / "request_wire_compatibility.json").read_text())
    assert stored.get("responses_routes")


def test_unavailable_responses_rolls_back_to_task_local_reasoning_effort_none(tmp_path, monkeypatch):
    """When /responses returns 404, never persist it; fall back to explicit reasoning_effort='none' (not omitted)."""
    monkeypatch.setattr(wire, "canonical_wire_evidence_root", lambda: tmp_path)
    wire._RESPONSES_ROUTES_CACHE.clear()
    hm = nt._openai_httpx_module()
    calls: list[tuple[str, dict]] = []
    model = "chat-only-model"

    def handler(request):
        payload = json.loads(request.content.decode("utf-8"))
        calls.append((request.url.path, payload))
        if request.url.path.endswith("/responses"):
            return hm.Response(404, json={"error": {"message": "Not Found"}})
        if payload.get("reasoning_effort") == "none":
            return hm.Response(200, json={
                "id": "chatcmpl_1",
                "object": "chat.completion",
                "created": 1797168000,
                "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK with none"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
            })
        return hm.Response(400, json={"error": {
            "message": ASTRA_400_MSG.format(model=model),
            "type": "invalid_request_error",
        }})

    transport = hm.MockTransport(handler)
    target = {
        "provider": "openai-compatible",
        "resolved_model": model,
        "usage_model": f"openai-compatible@custom::{model}",
        "base_url": GENERIC_BASE,
        "api_key": "test-key",
        "supports_openrouter_extensions": False,
    }
    llm = LLMClient()
    base_kwargs = {
        "model": model,
        "messages": [{"role": "user", "content": "Hello"}],
        "tools": _sample_tools(),
        "reasoning_effort": "medium",
        "max_tokens": 64,
    }
    with nt.attach_remote_client(
        openai.OpenAI(api_key="test-key", base_url=GENERIC_BASE, http_client=hm.Client(transport=transport), max_retries=0),
        httpx_mod=hm,
    ) as client:
        with _wire_scope():
            resp = llm._create_chat_completion_with_retries(client.chat.completions.create, dict(base_kwargs), target)
            msg, _ = llm._normalize_remote_response(resp.model_dump(), target, skip_cost_fetch=True, wire_completion=resp)

    assert msg["content"] == "OK with none"
    assert [p for p, _ in calls] == ["/v1/chat/completions", "/v1/responses", "/v1/chat/completions"]
    assert calls[2][1].get("reasoning_effort") == "none"
    # Neither the failed /responses route nor task-local effort='none' may be persisted durably.
    assert not (tmp_path / "state" / "request_wire_compatibility.json").exists()


def _wire_scope():
    from ouroboros.request_wire_recovery import request_wire_call_scope
    return request_wire_call_scope()


def test_non_copilot_responses_preserves_canonical_effort_fidelity():
    for eff in ("none", "minimal", "low", "medium", "high", "xhigh", "max"):
        out = cr._copilot_chat_to_responses_payload(
            {"model": "gpt-6.2-astra-2", "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": eff},
            is_copilot=False,
        )
        assert out["reasoning"] == {"effort": eff}


def test_responses_route_directive_matches_variant_phrasings():
    class _Err(Exception):
        def __init__(self, msg, status=400):
            self.status_code = status
            self.body = {"error": {"message": msg}}
            super().__init__(msg)

    assert cr.responses_route_directive(_Err(ASTRA_400_MSG.format(model="gpt-6.2-astra-2")))
    assert cr.responses_route_directive(_Err("This model is only supported in v1/responses and not in v1/chat/completions."))
    assert cr.responses_route_directive(_Err("Function tools with reasoning_effort are not supported. Use responses or set reasoning_effort to none."))
    assert not cr.responses_route_directive(_Err("Invalid API key", status=401))
    assert not cr.responses_route_directive(_Err("Context window exceeded", status=400))


def test_non_eligible_endpoint_skips_request_body_decode(tmp_path, monkeypatch):
    """DeepSeek/generic Chat endpoints with no learned route never read/parse the request body."""
    monkeypatch.setattr(wire, "canonical_wire_evidence_root", lambda: tmp_path)
    wire._RESPONSES_ROUTES_CACHE.clear()
    hm = nt._openai_httpx_module()

    class _PoisonRequest:
        method = "POST"
        url = hm.URL("https://api.deepseek.com/v1/chat/completions")

        def read(self):
            raise AssertionError("body must not be read for non-eligible endpoints")

    assert cr._prepare_request(_PoisonRequest(), hm) is None


@pytest.mark.parametrize("asynchronous", [False, True])
def test_rollback_under_main_send_scope_across_utc_second_tick(tmp_path, monkeypatch, asynchronous):
    """Crossing a 1s clock boundary during reactive /responses 404 still restores C1 custody for effort=none."""
    import datetime as dt
    from ouroboros import send_clock

    monkeypatch.setattr(wire, "canonical_wire_evidence_root", lambda: tmp_path)
    wire._RESPONSES_ROUTES_CACHE.clear()
    ticks = iter([
        dt.datetime(2026, 12, 13, 13, 16, 59, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 12, 13, 13, 17, 0, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 12, 13, 13, 17, 1, tzinfo=dt.timezone.utc),
    ])
    monkeypatch.setattr(send_clock, "_now", lambda: next(ticks))
    hm = nt._openai_httpx_module()
    calls: list[tuple[str, dict]] = []
    model = "clock-tick-model"

    def handler(request):
        payload = json.loads(request.content.decode("utf-8"))
        calls.append((request.url.path, payload))
        if request.url.path.endswith("/responses"):
            return hm.Response(404, json={"error": {"message": "Not Found"}})
        if payload.get("reasoning_effort") == "none":
            return hm.Response(200, json={
                "id": "chatcmpl_tick", "object": "chat.completion", "created": 1797168000, "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK after tick"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
            })
        return hm.Response(400, json={"error": {"message": ASTRA_400_MSG.format(model=model), "param": "tools", "code": "unsupported_value"}})

    transport = hm.MockTransport(handler)
    target = {"provider": "openai-compatible", "resolved_model": model, "usage_model": f"openai-compatible@custom::{model}",
              "base_url": GENERIC_BASE, "api_key": "test-key", "supports_openrouter_extensions": False}
    llm = LLMClient()
    req = {"model": model, "messages": [{"role": "user", "content": "Hello"}], "tools": _sample_tools(),
           "reasoning_effort": "medium", "max_tokens": 64}

    if asynchronous:
        async def run():
            async with nt.attach_remote_client(
                openai.AsyncOpenAI(api_key="test-key", base_url=GENERIC_BASE, http_client=hm.AsyncClient(transport=transport), max_retries=0),
                httpx_mod=hm, async_client=True,
            ) as client:
                with send_clock.MainSendClock(send_clock.SendClockPolicy("")).bound(), _wire_scope():
                    resp = await llm._create_chat_completion_with_retries_async(client.chat.completions.create, dict(req), target)
                    return llm._normalize_remote_response(resp.model_dump(), target, skip_cost_fetch=True, wire_completion=resp)[0]
        msg = asyncio.run(run())
    else:
        with nt.attach_remote_client(
            openai.OpenAI(api_key="test-key", base_url=GENERIC_BASE, http_client=hm.Client(transport=transport), max_retries=0),
            httpx_mod=hm,
        ) as client:
            with send_clock.MainSendClock(send_clock.SendClockPolicy("")).bound(), _wire_scope():
                resp = llm._create_chat_completion_with_retries(client.chat.completions.create, dict(req), target)
                msg, _ = llm._normalize_remote_response(resp.model_dump(), target, skip_cost_fetch=True, wire_completion=resp)

    assert msg["content"] == "OK after tick"
    assert [p for p, _ in calls] == ["/v1/chat/completions", "/v1/responses", "/v1/chat/completions"]
    assert calls[2][1].get("reasoning_effort") == "none"


def test_prescribed_none_composes_with_max_tokens_rename_and_temperature_drop(tmp_path, monkeypatch):
    """Task-local effort='none' composes cleanly with earlier/later rename_field and drop_field repairs."""
    monkeypatch.setattr(wire, "canonical_wire_evidence_root", lambda: tmp_path)
    wire._RESPONSES_ROUTES_CACHE.clear()
    hm = nt._openai_httpx_module()
    calls: list[dict] = []
    model = "composed-chat-model"

    def handler(request):
        payload = json.loads(request.content.decode("utf-8"))
        calls.append(payload)
        if "max_tokens" in payload:
            return hm.Response(400, json={"error": {
                "message": "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead.",
                "param": "max_tokens", "code": "unsupported_parameter",
            }})
        if payload.get("reasoning_effort") != "none":
            return hm.Response(400, json={"error": {
                "message": "Function tools with reasoning_effort are not supported. Set reasoning_effort to 'none'.",
                "param": "tools", "code": "unsupported_value",
            }})
        if "temperature" in payload:
            return hm.Response(400, json={"error": {
                "message": "Unsupported parameter: 'temperature' is not supported with this model.",
                "param": "temperature", "code": "unsupported_parameter",
            }})
        return hm.Response(200, json={
            "id": "chatcmpl_comp", "object": "chat.completion", "created": 1797168000, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Composed OK"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
        })

    transport = hm.MockTransport(handler)
    target = {"provider": "openai-compatible", "resolved_model": model, "usage_model": f"openai-compatible@custom::{model}",
              "base_url": GENERIC_BASE, "api_key": "test-key", "supports_openrouter_extensions": False}
    llm = LLMClient()
    req = {"model": model, "messages": [{"role": "user", "content": "Hi"}], "tools": _sample_tools(),
           "reasoning_effort": "medium", "max_tokens": 64, "temperature": 0.2}
    with nt.attach_remote_client(
        openai.OpenAI(api_key="test-key", base_url=GENERIC_BASE, http_client=hm.Client(transport=transport), max_retries=0),
        httpx_mod=hm,
    ) as client:
        with _wire_scope():
            resp = llm._create_chat_completion_with_retries(client.chat.completions.create, dict(req), target)
            msg, _ = llm._normalize_remote_response(resp.model_dump(), target, skip_cost_fetch=True, wire_completion=resp)

    assert msg["content"] == "Composed OK"
    assert len(calls) == 4
    assert calls[-1]["max_completion_tokens"] == 64
    assert calls[-1]["reasoning_effort"] == "none"
    assert "temperature" not in calls[-1]
    assert not (tmp_path / "state" / "request_wire_compatibility.json").exists()


def test_reactive_responses_strips_hint_temperature_and_keeps_explicit_temperature(tmp_path, monkeypatch):
    """Through real LLMClient.chat: default_temperature=0.2 hint strips on reactive /responses; explicit 0.0 stays."""
    monkeypatch.setattr(wire, "canonical_wire_evidence_root", lambda: tmp_path)
    wire._RESPONSES_ROUTES_CACHE.clear()
    hm = nt._openai_httpx_module()
    seen: list[tuple[str, dict]] = []
    model = "astra-reviewer"

    def handler(request):
        payload = json.loads(request.content.decode("utf-8"))
        seen.append((request.url.path, payload))
        if request.url.path.endswith("/chat/completions"):
            return hm.Response(400, json={"error": {"message": ASTRA_400_MSG.format(model=model)}})
        if "temperature" in payload and payload["temperature"] == 0.2:
            return hm.Response(400, json={"error": {"message": "temperature does not support 0.2", "param": "temperature", "code": "unsupported_value"}})
        return hm.Response(200, json=_responses_ok(model, "Reviewer OK"))

    transport = hm.MockTransport(handler)
    llm = LLMClient()
    mock_client = nt.attach_remote_client(
        openai.OpenAI(api_key="test-key", base_url=GENERIC_BASE, http_client=hm.Client(transport=transport), max_retries=0),
        httpx_mod=hm,
    )
    monkeypatch.setattr(llm, "_resolve_remote_target", lambda m, **_kw: {
        "provider": "openai-compatible", "resolved_model": model, "usage_model": f"openai-compatible@custom::{model}",
        "base_url": GENERIC_BASE, "api_key": "test-key", "supports_openrouter_extensions": False,
    })
    monkeypatch.setattr(llm, "_get_remote_client", lambda _t: mock_client)
    monkeypatch.setattr("ouroboros.llm.in_worker_process", lambda: False)
    with mock_client:
        msg, _ = llm.chat(
            messages=[{"role": "user", "content": "Review"}], model=f"openai-compatible::{model}",
            tools=_sample_tools(), reasoning_effort="high", max_tokens=64, default_temperature=0.2,
        )
        assert msg["content"] == "Reviewer OK"
        assert [p for p, _ in seen] == ["/v1/chat/completions", "/v1/responses"]
        assert "temperature" not in seen[1][1]
        # Now explicit temperature=0.0 is preserved on the learned /responses route.
        seen.clear()
        msg2, _ = llm.chat(
            messages=[{"role": "user", "content": "Review 2"}], model=f"openai-compatible::{model}",
            tools=_sample_tools(), reasoning_effort="high", max_tokens=64, temperature=0.0,
        )
        assert msg2["content"] == "Reviewer OK"
        assert [p for p, _ in seen] == ["/v1/responses"]
        assert seen[0][1].get("temperature") == 0.0


def test_proactive_and_learned_responses_404_evicts_and_falls_back_to_chat(tmp_path, monkeypatch):
    """Proactive Azure and stored learned /responses routes that 404 evict, strip replay keys, and fall back to Chat."""
    from ouroboros.copilot_native_custody import COPILOT_WIRE_KEY

    monkeypatch.setattr(wire, "canonical_wire_evidence_root", lambda: tmp_path)
    wire._RESPONSES_ROUTES_CACHE.clear()
    hm = nt._openai_httpx_module()
    seen: list[tuple[str, dict]] = []
    model = "gpt-6-legacy-chat"

    def handler(request):
        seen.append((request.url.path, json.loads(request.content.decode("utf-8"))))
        if request.url.path.endswith("/responses"):
            return hm.Response(404, json={"error": {"message": "Not Found"}})
        return hm.Response(200, json={
            "id": "chatcmpl_fb", "object": "chat.completion", "created": 1797168000, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Chat fallback OK"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 3, "total_tokens": 11},
        })

    transport = hm.MockTransport(handler)
    target = {"provider": "openai-compatible", "resolved_model": model, "usage_model": f"openai-compatible@azure-openai::{model}",
              "base_url": AZURE_BASE, "api_key": "test-key", "supports_openrouter_extensions": False}
    llm = LLMClient()
    req = {"model": model, "messages": [
        {"role": "assistant", "content": "prev", COPILOT_WIRE_KEY: [{"type": "reasoning", "id": "rs_1", "encrypted_content": "x"}]},
        {"role": "user", "content": "Hi"},
    ], "reasoning_effort": "low", "max_tokens": 32}
    with nt.attach_remote_client(
        openai.OpenAI(api_key="test-key", base_url=AZURE_BASE, http_client=hm.Client(transport=transport), max_retries=0),
        httpx_mod=hm,
    ) as client:
        with _wire_scope():
            resp = llm._create_chat_completion_with_retries(client.chat.completions.create, dict(req), target)
            msg, _ = llm._normalize_remote_response(resp.model_dump(), target, skip_cost_fetch=True, wire_completion=resp)

    assert msg["content"] == "Chat fallback OK"
    assert [p for p, _ in seen] == ["/openai/v1/responses", "/openai/v1/chat/completions"]
    assert COPILOT_WIRE_KEY not in seen[1][1]["messages"][0]

    # Stored learned route eviction on 404.
    seen.clear()
    learned_model = "stored-learned-model"
    assert wire.commit_responses_route(GENERIC_BASE, learned_model)
    assert wire.read_responses_route(GENERIC_BASE, learned_model)
    target2 = {"provider": "openai-compatible", "resolved_model": learned_model, "usage_model": f"openai-compatible@custom::{learned_model}",
               "base_url": GENERIC_BASE, "api_key": "test-key", "supports_openrouter_extensions": False}
    req2 = {"model": learned_model, "messages": [{"role": "user", "content": "Hi"}], "reasoning_effort": "low", "max_tokens": 32}
    with nt.attach_remote_client(
        openai.OpenAI(api_key="test-key", base_url=GENERIC_BASE, http_client=hm.Client(transport=transport), max_retries=0),
        httpx_mod=hm,
    ) as client:
        with _wire_scope():
            resp2 = llm._create_chat_completion_with_retries(client.chat.completions.create, dict(req2), target2)
            msg2, _ = llm._normalize_remote_response(resp2.model_dump(), target2, skip_cost_fetch=True, wire_completion=resp2)
    assert msg2["content"] == "Chat fallback OK"
    assert [p for p, _ in seen] == ["/v1/responses", "/v1/chat/completions"]
    assert not wire.read_responses_route(GENERIC_BASE, learned_model)


def test_endpoint_root_normalizes_default_ports_and_query_params():
    assert cr._endpoint_root("https://gateway.example.test:443/v1?api-version=2025-01-01") == "https://gateway.example.test/v1"
    assert cr._endpoint_root("https://gateway.example.test/v1/chat/completions") == "https://gateway.example.test/v1"
    assert cr._endpoint_root("http://localhost:80/v1?foo=bar") == "http://localhost/v1"
    assert cr._endpoint_root("http://localhost:8080/v1/responses") == "http://localhost:8080/v1"
    assert not cr.uses_copilot_responses(AZURE_BASE, "mai-code-1")


def test_prescribed_none_supersedes_earlier_effort_clamp(tmp_path, monkeypatch):
    """An earlier effort step-down (max->high) is superseded cleanly when tools prescribe reasoning_effort='none'."""
    monkeypatch.setattr(wire, "canonical_wire_evidence_root", lambda: tmp_path)
    wire._RESPONSES_ROUTES_CACHE.clear()
    hm = nt._openai_httpx_module()
    calls: list[dict] = []
    model = "clamped-then-none-model"

    def handler(request):
        payload = json.loads(request.content.decode("utf-8"))
        calls.append(payload)
        if payload.get("reasoning_effort") == "max":
            return hm.Response(400, json={"error": {
                "message": "Invalid value 'max' for reasoning_effort. Supported values are: 'low', 'medium', 'high'.",
                "param": "reasoning_effort", "code": "invalid_value",
            }})
        if payload.get("reasoning_effort") != "none":
            return hm.Response(400, json={"error": {
                "message": "Function tools with reasoning_effort are not supported. Set reasoning_effort to 'none'.",
                "param": "tools", "code": "unsupported_value",
            }})
        return hm.Response(200, json={
            "id": "chatcmpl_sup", "object": "chat.completion", "created": 1797168000, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Superseded OK"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
        })

    transport = hm.MockTransport(handler)
    target = {"provider": "openai-compatible", "resolved_model": model, "usage_model": f"openai-compatible@custom::{model}",
              "base_url": GENERIC_BASE, "api_key": "test-key", "supports_openrouter_extensions": False}
    llm = LLMClient()
    req = {"model": model, "messages": [{"role": "user", "content": "Hi"}], "tools": _sample_tools(),
           "reasoning_effort": "max", "max_tokens": 64}
    with nt.attach_remote_client(
        openai.OpenAI(api_key="test-key", base_url=GENERIC_BASE, http_client=hm.Client(transport=transport), max_retries=0),
        httpx_mod=hm,
    ) as client:
        with _wire_scope():
            resp = llm._create_chat_completion_with_retries(client.chat.completions.create, dict(req), target)
            msg, _ = llm._normalize_remote_response(resp.model_dump(), target, skip_cost_fetch=True, wire_completion=resp)

    assert msg["content"] == "Superseded OK"
    assert [c.get("reasoning_effort") for c in calls] == ["max", "high", "none"]
