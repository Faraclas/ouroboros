"""Native Anthropic thinking + temperature contract and wire recovery.

Covers:
1. Nonbinding ``default_temperature`` hints (e.g. reviewer ``default_temperature=0.2``)
   are omitted on native Anthropic requests when thinking is enabled/adaptive
   (``reasoning_effort`` != ``"none"``), on both sync ``chat`` and async ``chat_async``,
   streaming and non-streaming, direct Anthropic and named Azure Foundry connections.
2. Nonbinding ``default_temperature`` hints are still sent when thinking is disabled
   (``reasoning_effort="none"``).
3. Explicit caller ``temperature`` intent (including ``0.0``) is sent on Attempt 1;
   when Anthropic (or a forwarding proxy) rejects non-1 ``temperature`` under active
   thinking, request-wire recovery drops ONLY ``temperature`` while preserving
   ``thinking`` / ``output_config`` (or ``reasoning_effort``), discloses the action in
   ``usage["request_wire"]``, learns under the thinking-enabled profile only, and never
   leaks that drop into ``reasoning_effort="none"`` calls.
"""
from __future__ import annotations

import asyncio
import copy
import json

import pytest
import requests

from ouroboros.llm import LLMClient
from ouroboros.usage_accounting import UsageScope, usage_scope
from tests.test_request_wire_recovery_phase2b import _Response, _store, _target
from tests.test_request_wire_recovery_phase2b import evidence_root as _evidence_root

evidence_root = _evidence_root

_LIVE_ANTHROPIC_400 = {
    "type": "error",
    "error": {
        "type": "invalid_request_error",
        "message": (
            "`temperature` may only be set to 1 when thinking is enabled or in adaptive mode. "
            "Please consult our documentation at "
            "https://platform.claude.com/docs/en/build-with-claude/extended-thinking"
        ),
    },
    "request_id": "req_011ChyxRj1hLo9X38iDmbbbu",
}

_TOOLS = [{
    "type": "function",
    "function": {
        "name": "ping",
        "description": "Echo check",
        "parameters": {"type": "object", "properties": {}},
    },
}]


def _json_response(url: str, status: int, body: dict) -> requests.Response:
    resp = requests.Response()
    resp.url = url
    resp.status_code = status
    resp.reason = "Bad Request" if status >= 400 else "OK"
    resp._content = json.dumps(body).encode("utf-8")
    return resp


def _sse_response(url: str, text: str = "OK") -> requests.Response:
    events = [
        ("message_start", {"type": "message_start", "message": {
            "id": "msg_stream_1", "type": "message", "role": "assistant",
            "model": "claude-opus-5-5", "content": [], "stop_reason": None,
            "stop_sequence": None, "usage": {"input_tokens": 12, "output_tokens": 1},
        }}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                           "usage": {"output_tokens": 4}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    raw = "".join(f"event: {kind}\ndata: {json.dumps(data)}\n\n" for kind, data in events)
    resp = requests.Response()
    resp.url = url
    resp.status_code = 200
    resp.reason = "OK"
    resp._content = raw.encode("utf-8")
    resp.iter_content = lambda chunk_size=1, decode_unicode=False: iter([raw.encode("utf-8")])
    return resp


def _anthropic_target(base_url: str, model: str = "claude-opus-5-5", connection: str = "") -> dict:
    usage_model = f"anthropic@{connection}::{model}" if connection else f"anthropic/{model}"
    return {
        "provider": "anthropic",
        "resolved_model": model,
        "usage_model": usage_model,
        "api_key": "sk-ant-fixture",
        "base_url": base_url,
        "default_headers": {},
        "contract_headers": {"anthropic-version": "2023-06-01"},
        "supports_openrouter_extensions": False,
        "supports_generation_cost": False,
        "connection": connection,
    }


def _invoke(client: LLMClient, asynchronous: bool, **kwargs):
    if asynchronous:
        return asyncio.run(client.chat_async(**kwargs))
    return client.chat(**kwargs)


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("effort,expected_effort", [
    ("high", "high"),
    ("medium", "medium"),
    ("minimal", "low"),
])
@pytest.mark.parametrize("base_url,connection", [
    ("https://api.anthropic.com/v1", ""),
    ("https://elias-ai-foundry-centralus.services.ai.azure.com/anthropic/v1", "azure-anthropic"),
])
def test_native_anthropic_omits_default_temperature_hint_when_thinking_enabled(
    evidence_root, tmp_path, monkeypatch, asynchronous, stream, effort, expected_effort, base_url, connection,
):
    sent = []

    def post(url, **kwargs):
        sent.append(copy.deepcopy(kwargs["json"]))
        if kwargs["json"].get("stream"):
            return _sse_response(url, "OK")
        return _json_response(url, 200, {
            "content": [{"type": "text", "text": "OK"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 2},
        })

    monkeypatch.setattr("ouroboros.llm.in_worker_process", lambda: False)
    monkeypatch.setattr(requests, "post", post)
    client = LLMClient(api_key="unused")
    target = _anthropic_target(base_url, connection=connection)
    monkeypatch.setattr(client, "_resolve_remote_target", lambda _model: copy.deepcopy(target))

    route = f"anthropic@{connection}::claude-opus-5-5" if connection else "anthropic::claude-opus-5-5"
    with usage_scope(UsageScope(drive_root=tmp_path / "ledger", task_id="ant-hint-thinking")):
        message, _usage = _invoke(
            client,
            asynchronous,
            messages=[{"role": "user", "content": "Review"}],
            model=route,
            tools=_TOOLS,
            reasoning_effort=effort,
            max_tokens=64,
            default_temperature=0.2,
            stream=stream,
        )

    assert message["content"] == "OK"
    assert len(sent) == 1
    assert "temperature" not in sent[0]
    assert sent[0]["thinking"] == {"type": "adaptive"}
    assert sent[0]["output_config"] == {"effort": expected_effort}
    assert sent[0].get("tools")


@pytest.mark.parametrize("asynchronous", [False, True])
def test_native_anthropic_preserves_default_temperature_hint_when_thinking_disabled(
    evidence_root, tmp_path, monkeypatch, asynchronous,
):
    sent = []

    def post(url, **kwargs):
        sent.append(copy.deepcopy(kwargs["json"]))
        return _json_response(url, 200, {
            "content": [{"type": "text", "text": "OK"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 2},
        })

    monkeypatch.setattr("ouroboros.llm.in_worker_process", lambda: False)
    monkeypatch.setattr(requests, "post", post)
    client = LLMClient(api_key="unused")
    target = _anthropic_target("https://elias-ai-foundry-centralus.services.ai.azure.com/anthropic/v1",
                               connection="azure-anthropic")
    monkeypatch.setattr(client, "_resolve_remote_target", lambda _model: copy.deepcopy(target))

    with usage_scope(UsageScope(drive_root=tmp_path / "ledger", task_id="ant-hint-none")):
        message, _usage = _invoke(
            client,
            asynchronous,
            messages=[{"role": "user", "content": "Review"}],
            model="anthropic@azure-anthropic::claude-opus-5-5",
            tools=_TOOLS,
            reasoning_effort="none",
            max_tokens=64,
            default_temperature=0.2,
        )

    assert message["content"] == "OK"
    assert len(sent) == 1
    assert sent[0]["thinking"] == {"type": "disabled"}
    assert sent[0]["temperature"] == 0.2


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("explicit_temp", [0.2, 0.0])
def test_native_anthropic_explicit_temperature_recovers_without_dropping_thinking_and_scopes_learning(
    evidence_root, tmp_path, monkeypatch, asynchronous, explicit_temp,
):
    sent = []

    def post(url, **kwargs):
        body = copy.deepcopy(kwargs["json"])
        sent.append(body)
        thinking_type = (body.get("thinking") or {}).get("type")
        if thinking_type == "adaptive" and "temperature" in body and body["temperature"] != 1:
            return _json_response(url, 400, _LIVE_ANTHROPIC_400)
        return _json_response(url, 200, {
            "content": [{"type": "text", "text": "OK"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 2},
        })

    monkeypatch.setattr("ouroboros.llm.in_worker_process", lambda: False)
    monkeypatch.setattr(requests, "post", post)
    client = LLMClient(api_key="unused")
    target = _anthropic_target("https://elias-ai-foundry-centralus.services.ai.azure.com/anthropic/v1",
                               connection="azure-anthropic")
    monkeypatch.setattr(client, "_resolve_remote_target", lambda _model: copy.deepcopy(target))

    with usage_scope(UsageScope(drive_root=tmp_path / "ledger", task_id="ant-explicit-recover")):
        # Call 1: explicit temperature is sent on Attempt 1, rejected with real Anthropic 400,
        # and recovered cleanly on Attempt 2 with temperature dropped and thinking preserved.
        msg1, usage1 = _invoke(
            client,
            asynchronous,
            messages=[{"role": "user", "content": "Review"}],
            model="anthropic@azure-anthropic::claude-opus-5-5",
            tools=_TOOLS,
            reasoning_effort="high",
            max_tokens=64,
            temperature=explicit_temp,
            default_temperature=0.2,
        )
        assert msg1["content"] == "OK"
        assert len(sent) == 2
        assert sent[0]["temperature"] == explicit_temp
        assert sent[0]["thinking"] == {"type": "adaptive"}
        assert "temperature" not in sent[1]
        assert sent[1]["thinking"] == {"type": "adaptive"}
        assert sent[1]["output_config"] == {"effort": "high"}
        assert any(
            item["action"].get("kind") == "drop_field" and item["action"].get("fields") == ["temperature"]
            for item in usage1["request_wire"]["applied_actions"]
        )
        assert _store(evidence_root) is not None

        # Call 2: learned compatibility applies on Attempt 1 for adaptive thinking (0 retries).
        msg2, _usage2 = _invoke(
            client,
            asynchronous,
            messages=[{"role": "user", "content": "Review again"}],
            model="anthropic@azure-anthropic::claude-opus-5-5",
            tools=_TOOLS,
            reasoning_effort="high",
            max_tokens=64,
            temperature=explicit_temp,
        )
        assert msg2["content"] == "OK"
        assert len(sent) == 3
        assert "temperature" not in sent[2]
        assert sent[2]["thinking"] == {"type": "adaptive"}

        # Call 3: thinking disabled (effort="none") has a distinct profile and still sends temperature.
        msg3, _usage3 = _invoke(
            client,
            asynchronous,
            messages=[{"role": "user", "content": "No thinking"}],
            model="anthropic@azure-anthropic::claude-opus-5-5",
            tools=_TOOLS,
            reasoning_effort="none",
            max_tokens=64,
            temperature=explicit_temp,
        )
        assert msg3["content"] == "OK"
        assert len(sent) == 4
        assert sent[3]["thinking"] == {"type": "disabled"}
        assert sent[3]["temperature"] == explicit_temp


@pytest.mark.parametrize("error_body", [
    {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "param": "max_tokens",
            "message": "`temperature` may only be set to 1 when thinking is enabled or in adaptive mode.",
        },
    },
    {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "param": "temperature",
            "enum": [1.0],
            "value": 0.2,
            "message": "`temperature` may only be set to 1 when thinking is enabled or in adaptive mode.",
        },
    },
])
def test_thinking_temperature_recovery_respects_param_and_value_guards(
    evidence_root, tmp_path, monkeypatch, error_body,
):
    sent = []

    def post(url, **kwargs):
        sent.append(copy.deepcopy(kwargs["json"]))
        return _json_response(url, 400, error_body)

    monkeypatch.setattr("ouroboros.llm.in_worker_process", lambda: False)
    monkeypatch.setattr(requests, "post", post)
    client = LLMClient(api_key="unused")
    target = _anthropic_target("https://api.anthropic.com/v1")
    monkeypatch.setattr(client, "_resolve_remote_target", lambda _model: copy.deepcopy(target))

    with usage_scope(UsageScope(drive_root=tmp_path / "ledger", task_id="ant-guards")):
        with pytest.raises(requests.HTTPError):
            client.chat(
                messages=[{"role": "user", "content": "Review"}],
                model="anthropic::claude-opus-5-5",
                reasoning_effort="high",
                max_tokens=64,
                temperature=0.2,
            )

    assert len(sent) == 1
    assert sent[0]["temperature"] == 0.2


def test_openai_compatible_proxy_forwarding_anthropic_thinking_temperature_400_recovers(
    evidence_root, tmp_path,
):
    from ouroboros.request_wire_recovery import request_wire_call_scope
    from tests.test_effort_compatibility import _error, _exception

    target = _target("openai-compatible", "claude-opus-5.5")
    source = {
        "model": target["resolved_model"],
        "messages": [{"role": "user", "content": "Review"}],
        "max_tokens": 64,
        "reasoning_effort": "high",
        "temperature": 0.2,
    }
    sent = []

    def send(**candidate):
        sent.append(copy.deepcopy(candidate))
        if "temperature" in candidate and candidate.get("reasoning_effort") != "none":
            raise _exception(_error(_LIVE_ANTHROPIC_400["error"]["message"]))
        return _Response()

    client = LLMClient(api_key="unused")
    with usage_scope(UsageScope(drive_root=tmp_path / "ledger", task_id="compat-ant-400")):
        with request_wire_call_scope():
            resp = client._create_chat_completion_with_retries(send, source, target)
            msg, usage = client._normalize_remote_response(resp.model_dump(), target, skip_cost_fetch=True)
        assert msg["content"] == "ok"
        assert len(sent) == 2
        assert sent[0]["temperature"] == 0.2 and sent[0]["reasoning_effort"] == "high"
        assert "temperature" not in sent[1] and sent[1]["reasoning_effort"] == "high"
        assert any(
            item["action"].get("fields") == ["temperature"]
            for item in usage["request_wire"]["applied_actions"]
        )

        # Follow-up high-effort call reuses the value-scoped drop on Attempt 1 (0 retries).
        with request_wire_call_scope():
            resp2 = client._create_chat_completion_with_retries(send, source, target)
            msg2, _ = client._normalize_remote_response(resp2.model_dump(), target, skip_cost_fetch=True)
        assert msg2["content"] == "ok"
        assert len(sent) == 3
        assert "temperature" not in sent[2] and sent[2]["reasoning_effort"] == "high"

        # Follow-up reasoning_effort="none" call on the SAME proxy route still sends explicit temperature.
        none_source = {**source, "reasoning_effort": "none"}
        with request_wire_call_scope():
            resp3 = client._create_chat_completion_with_retries(send, none_source, target)
            msg3, _ = client._normalize_remote_response(resp3.model_dump(), target, skip_cost_fetch=True)
        assert msg3["content"] == "ok"
        assert len(sent) == 4
        assert sent[3]["reasoning_effort"] == "none" and sent[3]["temperature"] == 0.2
