"""Request-wire recovery for max_tokens <-> max_completion_tokens carrier swaps.

OpenAI-compatible endpoints such as Azure OpenAI (/openai/v1) reject ``max_tokens``
on newer reasoning/GPT models with HTTP 400 ``unsupported_parameter`` instructing the
caller to use ``max_completion_tokens`` instead. The first request retries once with
``max_completion_tokens`` and commits the route-scoped ``rename_field`` action so
subsequent calls send ``max_completion_tokens`` on attempt 1 with zero retries.
"""

from __future__ import annotations

import copy
import json

import pytest

from ouroboros.llm import LLMClient
from ouroboros.llm_probe import probe_provider_readiness
from ouroboros.request_wire_recovery import request_wire_call_scope
from ouroboros.usage_accounting import UsageScope, usage_scope
from tests.test_request_wire_recovery_phase2b import _Response, _target
from tests.test_request_wire_recovery_phase2b import evidence_root as _evidence_root

evidence_root = _evidence_root  # noqa: F811 - pytest fixture re-export

AZURE_MAX_TOKENS_REFUSAL = {
    "error": {
        "message": "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead.",
        "type": "invalid_request_error",
        "param": "max_tokens",
        "code": "unsupported_parameter",
    }
}


class _BadRequest(RuntimeError):
    def __init__(self, body, status: int = 400):
        body = copy.deepcopy(body)
        super().__init__(f"Error code: {status} - {json.dumps(body)}")
        self.status_code = status
        self.body = body


def _azure_target():
    target = _target(provider="openai-compatible", model="gpt-6.2-sol")
    target["base_url"] = "https://example.openai.azure.com/openai/v1"
    return target


def _payload():
    return {
        "model": "gpt-6.2-sol",
        "messages": [{"role": "user", "content": "Reply with OK."}],
        "max_tokens": 128,
        "reasoning_effort": "medium",
    }


def _run(create, payload, tmp_path, label):
    target = _azure_target()
    client = LLMClient(api_key="unused")
    with request_wire_call_scope(), usage_scope(UsageScope(drive_root=tmp_path / label, task_id=label)):
        response = client._create_chat_completion_with_retries(create, payload, target)
        return client._normalize_remote_response(response.model_dump(), target, skip_cost_fetch=True)


def test_max_tokens_refusal_retries_once_and_learns_for_subsequent_calls(evidence_root, tmp_path):
    sent = []

    def create(**candidate):
        sent.append(copy.deepcopy(candidate))
        if "max_tokens" in candidate:
            raise _BadRequest(AZURE_MAX_TOKENS_REFUSAL)
        return _Response()

    _msg1, usage1 = _run(create, _payload(), tmp_path, "first")
    assert len(sent) == 2
    assert "max_tokens" in sent[0] and "max_completion_tokens" not in sent[0]
    assert "max_tokens" not in sent[1] and sent[1]["max_completion_tokens"] == 128
    assert usage1["request_wire"]["applied_actions"][0]["action"]["kind"] == "rename_field"

    sent.clear()
    _msg2, _usage2 = _run(create, _payload(), tmp_path, "second")
    assert len(sent) == 1
    assert "max_tokens" not in sent[0] and sent[0]["max_completion_tokens"] == 128


def test_max_tokens_value_error_does_not_rename(evidence_root, tmp_path):
    sent = []

    def create(**candidate):
        sent.append(copy.deepcopy(candidate))
        raise _BadRequest({
            "error": {
                "message": "Invalid value for 'max_tokens': must be between 1 and 4096.",
                "type": "invalid_request_error",
                "param": "max_tokens",
                "code": "invalid_value",
            }
        })

    with pytest.raises(_BadRequest):
        _run(create, _payload(), tmp_path, "value_err")
    assert len(sent) == 1


def test_probe_retries_with_max_completion_tokens_on_400(tmp_path):
    sent = []

    class _Completions:
        def create(self, **payload):
            sent.append(copy.deepcopy(payload))
            if "max_tokens" in payload:
                raise _BadRequest(AZURE_MAX_TOKENS_REFUSAL)
            return _Response()

    class _Chat:
        completions = _Completions()

    class _Remote:
        chat = _Chat()

        def with_options(self, **_kwargs):
            return self

    client = LLMClient(api_key="unused")
    client._resolve_remote_target = lambda _model, settings=None: _azure_target()
    client._new_remote_client = lambda _target: _Remote()
    with usage_scope(UsageScope(drive_root=tmp_path / "probe", task_id="probe")):
        result = probe_provider_readiness(client, "openai-compatible@azure-openai::gpt-6.2-sol", settings={})
    assert result["ok"] is True
    assert len(sent) == 2
    assert "max_tokens" in sent[0]
    assert "max_tokens" not in sent[1] and sent[1]["max_completion_tokens"] > 0
