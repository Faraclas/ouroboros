"""decide(): provider-neutral questions over both Decisions wires, typed non-raising results.

Response bodies below are the shapes the live endpoints returned on 2026-12-13
(Copilot /v1/decisions, Azure /openai/v1/decisions, Azure Foundry /providers/microsoft/v1/systemone).
"""

import asyncio
import json

import httpx
import pytest
import requests

import ouroboros.llm_decisions as decisions
from ouroboros.decision_models import (
    OPENAI_DECISIONS, SYSTEMONE, decision_endpoint, foundry_decision_protocol, listed_decision_protocol,
)

QUESTIONS = [
    {"name": "route", "type": "choice", "instructions": "Which team?",
     "choices": {"billing": "money", "engineering": "bugs", "cannot_tell": "unclear"}},
    {"name": "prod", "type": "predicate", "instructions": "Does it touch production?",
     "criteria": {"true": "changes prod", "false": "does not"}},
    {"name": "sev", "type": "score", "instructions": "Severity", "levels": ["low", "high"]},
]

OPENAI_BODY = {"model": "gpt-6-luna", "answers": [
    {"type": "choice", "name": "route", "choice": "engineering", "confidence": 0.79, "probabilities": [
        {"value": "billing", "probability": 0.02}, {"value": "engineering", "probability": 0.86},
        {"value": "cannot_tell", "probability": 0.12}]},
    {"type": "predicate", "name": "prod", "probability": 0.5},
    {"type": "score", "name": "sev", "score": 0.9, "confidence": 0.8, "probabilities": [
        {"value": 0, "label": "low", "probability": 0.1}, {"value": 1, "label": "high", "probability": 0.9}]}],
    "usage": {"input_tokens": 265, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 0, "total_tokens": 265}}

SYSTEMONE_BODY = {"model": "microsoft-decision-1.1", "answers": {
    "prod": {"type": "noul", "noul": 0.6473506947816986},
    "route": {"type": "choice", "choice": "engineering", "confidence": 0.69,
              "probabilities": {"billing": 0.0074, "cannot_tell": 0.199, "engineering": 0.7935}},
    "sev": {"type": "score", "score": 0.99, "confidence": 0.98, "legend": {"0": "low", "1": "high"},
            "probabilities": {"0": 0.008, "1": 0.992}}},
    "usage": {"input_tokens": 76, "output_tokens": 3}}

COPILOT = {"provider": "openai-compatible", "resolved_model": "gpt-6-luna-decisions",
           "usage_model": "openai-compatible/gpt-6-luna-decisions", "api_key": "k",
           "base_url": "https://api.business.githubcopilot.com", "default_headers": {"Editor-Version": "x"}}
FOUNDRY = {"provider": "openai-compatible", "resolved_model": "decision-1-1",
           "usage_model": "openai-compatible@azure-openai::decision-1-1", "api_key": "k",
           "base_url": "https://res.openai.azure.com/openai/v1", "default_headers": {}}


def test_endpoints_and_protocol_facts():
    assert decision_endpoint("https://api.business.githubcopilot.com", OPENAI_DECISIONS) == \
        "https://api.business.githubcopilot.com/v1/decisions"
    assert decision_endpoint("https://api.business.githubcopilot.com/", SYSTEMONE) == \
        "https://api.business.githubcopilot.com/v1/systemone"
    assert decision_endpoint("https://res.openai.azure.com/openai/v1", OPENAI_DECISIONS) == \
        "https://res.openai.azure.com/openai/v1/decisions"
    assert decision_endpoint("https://res.openai.azure.com/openai/v1", SYSTEMONE) == \
        "https://res.openai.azure.com/providers/microsoft/v1/systemone"
    with pytest.raises(ValueError):
        decision_endpoint("https://x.test", "chat")
    assert listed_decision_protocol({"supported_endpoints": ["/v1/decisions"]}) == OPENAI_DECISIONS
    assert listed_decision_protocol({"supported_endpoints": ["/v1/systemone"]}) == SYSTEMONE
    assert listed_decision_protocol({"supported_endpoints": ["/chat/completions"]}) == ""
    assert foundry_decision_protocol("Microsoft-Decision-1.1") == SYSTEMONE
    assert foundry_decision_protocol("gpt-6-luna") == OPENAI_DECISIONS
    assert foundry_decision_protocol("gpt-6.2-sol") == ""


def test_wire_payloads_for_both_protocols():
    parsed = [decisions._question(q) for q in QUESTIONS]
    image = [{"media_type": "image/png", "data_base64": "AAAA"}]
    openai = decisions._openai_payload("m", {"a": 1}, parsed, image)
    assert openai["questions"][0]["choices"][0] == {"value": "billing", "description": "money"}
    assert openai["questions"][1]["type"] == "predicate" and "True means: changes prod" in openai["questions"][1]["instructions"]
    assert openai["questions"][2]["levels"] == [{"label": "low"}, {"label": "high"}]
    content = openai["input"][0]["content"]
    assert content[0] == {"type": "input_text", "text": '{"a": 1}'}
    assert content[1] == {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}
    assert decisions._openai_payload("m", "plain", parsed, [])["input"] == "plain"

    one = decisions._systemone_payload("m", "state", parsed, image)
    assert one["questions"]["route"]["criteria"]["engineering"] == "bugs"
    assert one["questions"]["prod"] == {"type": "noul", "instructions": "Does it touch production?",
                                        "criteria": {"true": "changes prod", "false": "does not"}}
    assert one["questions"]["sev"]["criteria"] == ["low", "high"]
    assert one["assets"] == {"image_0.png": {"type": "image", "format": "png", "data_base64": "AAAA"}}
    assert one["state"] == "state\nimage:image_0.png"
    # A JSON state keeps every field (even one named "images"): it travels serialized beside the references.
    assert decisions._systemone_payload("m", {"images": "own"}, parsed, image)["state"] == \
        '{"images": "own"}\nimage:image_0.png'


@pytest.mark.parametrize("bad", [
    [], [{"name": "a", "type": "choice", "instructions": "x", "choices": ["only"]}],
    [{"name": "a", "type": "vibe", "instructions": "x"}],
    [{"name": "a", "type": "predicate", "instructions": "x"}, {"name": "a", "type": "predicate", "instructions": "y"}],
    [None], ["not a question"],
])
def test_invalid_questions_return_a_typed_result_before_any_io(monkeypatch, bad):
    monkeypatch.setattr("ouroboros.llm_routing.resolve_target", lambda *a, **k: pytest.fail("no target read"))
    result = decisions.decide("openai-compatible::m", "s", bad)
    assert (result.ok, result.error_class) == (False, "invalid_question")


@pytest.mark.parametrize("state", [{"x": object()}, 42, None])
def test_unencodable_state_is_refused_before_any_io(monkeypatch, state):
    monkeypatch.setattr("ouroboros.llm_routing.resolve_target", lambda *a, **k: pytest.fail("no target read"))
    assert decisions.decide("openai-compatible::m", state, QUESTIONS).error_class == "invalid_question"


class _Response:
    def __init__(self, status, body, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)


def _route(monkeypatch, target, body, status=200, headers=None):
    sent = []

    def post(url, headers=None, json=None, timeout=None, **_kwargs):
        sent.append((url, headers, json))
        return _Response(status, body, {"x-request-id": "req-1"})

    monkeypatch.setattr("ouroboros.llm_routing.resolve_target", lambda model, settings=None: dict(target))
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr("ouroboros.llm_probe._accounted_send", lambda t, payload, send, *, source: send(payload))
    return sent


def test_openai_decisions_result_is_typed(monkeypatch):
    sent = _route(monkeypatch, COPILOT, OPENAI_BODY)
    result = decisions.decide("openai-compatible::gpt-6-luna-decisions", "API 500s", QUESTIONS, protocol=OPENAI_DECISIONS)
    assert result.ok and result.protocol == OPENAI_DECISIONS and result.error_class == ""
    assert (result.label, result.confidence, result.abstained, result.refused) == ("engineering", 0.79, False, False)
    assert result.answers["prod"].probability == 0.5 and result.answers["sev"].probabilities == {"low": 0.1, "high": 0.9}
    assert result.usage["input_tokens"] == 265 and result.request_id == "req-1"
    url, headers, payload = sent[0]
    assert url == "https://api.business.githubcopilot.com/v1/decisions"
    assert headers["Authorization"] == "Bearer k" and headers["Editor-Version"] == "x"
    assert payload["model"] == "gpt-6-luna-decisions"


def test_systemone_result_maps_noul_and_score_levels(monkeypatch):
    sent = _route(monkeypatch, FOUNDRY, SYSTEMONE_BODY)
    result = decisions.decide("openai-compatible@azure-openai::decision-1-1", "API 500s",
                              [QUESTIONS[2], QUESTIONS[0], QUESTIONS[1]], protocol=SYSTEMONE)
    assert result.ok and sent[0][0] == "https://res.openai.azure.com/providers/microsoft/v1/systemone"
    assert result.label == "high" and result.confidence == 0.98  # first question is the score
    assert result.answers["prod"].kind == "predicate" and result.answers["prod"].probability == pytest.approx(0.6474, abs=1e-4)
    assert result.answers["sev"].probabilities == {"low": 0.008, "high": 0.992}
    assert list(result.answers) == ["sev", "route", "prod"]


def test_abstention_refusal_and_predicate_primary(monkeypatch):
    body = {"answers": [{"type": "choice", "name": "route", "choice": "cannot_tell", "confidence": 0.9},
                        {"type": "refusal", "name": "prod"}, {"type": "score", "name": "sev", "score": 0.0}],
            "usage": {}}
    _route(monkeypatch, COPILOT, body)
    result = decisions.decide("openai-compatible::gpt-6-luna-decisions", "s", QUESTIONS, protocol=OPENAI_DECISIONS)
    assert result.ok and result.abstained and result.refused and result.answers["prod"].refused
    _route(monkeypatch, COPILOT, {"answers": [{"type": "predicate", "name": "prod", "probability": 0.2}]})
    result = decisions.decide("openai-compatible::gpt-6-luna-decisions", "s", [QUESTIONS[1]], protocol=OPENAI_DECISIONS)
    assert (result.label, result.confidence) == ("false", 0.8)


def test_missing_answer_is_malformed_not_a_decision(monkeypatch):
    _route(monkeypatch, COPILOT, {"answers": [{"type": "choice", "name": "route", "choice": "billing"}]})
    result = decisions.decide("openai-compatible::gpt-6-luna-decisions", "s", QUESTIONS, protocol=OPENAI_DECISIONS)
    assert (result.ok, result.error_class, result.label) == (False, "malformed_response", "")


@pytest.mark.parametrize("body", [
    [1, 2], "text", {"answers": "x"}, {"answers": 5},
    {"answers": [{"type": "choice", "name": "route", "choice": "marketing"}]},  # a label nobody offered
    {"answers": [{"type": "predicate", "name": "route", "probability": 0.9}]},  # wrong kind
    {"answers": [{"type": "choice", "name": "route", "choice": "billing"}], "usage": []},  # malformed usage
    {"answers": [{"type": "choice", "name": "route", "choice": "billing",
                  "probabilities": [{"value": "refunds", "probability": 0.9}]}]},  # unoffered probability key
])
def test_invalid_bodies_are_malformed_and_keep_custody_ids(monkeypatch, body):
    _route(monkeypatch, COPILOT, body)
    result = decisions.decide("openai-compatible::gpt-6-luna-decisions", "s", [QUESTIONS[0]], protocol=OPENAI_DECISIONS)
    assert (result.ok, result.error_class, result.request_id) == (False, "malformed_response", "req-1")


def test_score_levels_must_be_the_offered_ones(monkeypatch):
    bad = {"answers": [{"type": "score", "name": "sev", "score": 0.5,
                        "probabilities": [{"label": "apocalyptic", "probability": 0.9}]}]}
    _route(monkeypatch, COPILOT, bad)
    assert decisions.decide("openai-compatible::x", "s", [QUESTIONS[2]], protocol=OPENAI_DECISIONS).error_class == \
        "malformed_response"
    unlabelled = {"answers": [{"type": "score", "name": "sev", "score": 0.9,
                               "probabilities": [{"value": 0, "probability": 0.1}, {"value": 1, "probability": 0.9}]}]}
    _route(monkeypatch, COPILOT, unlabelled)
    result = decisions.decide("openai-compatible::x", "s", [QUESTIONS[2]], protocol=OPENAI_DECISIONS)
    assert result.ok and result.label == "high" and result.answers["sev"].probabilities == {"low": 0.1, "high": 0.9}


_NAN, _INF = float("nan"), float("inf")


@pytest.mark.parametrize("protocol,body,question", [
    # OpenAI Decisions wire: confidence, predicate probability and per-option probabilities.
    (OPENAI_DECISIONS, {"answers": [{"type": "choice", "name": "route", "choice": "billing", "confidence": 1.2}]}, 0),
    (OPENAI_DECISIONS, {"answers": [{"type": "choice", "name": "route", "choice": "billing", "confidence": -0.1}]}, 0),
    (OPENAI_DECISIONS, {"answers": [{"type": "choice", "name": "route", "choice": "billing", "confidence": _NAN}]}, 0),
    (OPENAI_DECISIONS, {"answers": [{"type": "choice", "name": "route", "choice": "billing",
                                     "probabilities": [{"value": "billing", "probability": 1.5}]}]}, 0),
    (OPENAI_DECISIONS, {"answers": [{"type": "choice", "name": "route", "choice": "billing",
                                     "probabilities": [{"value": "billing", "probability": _INF}]}]}, 0),
    (OPENAI_DECISIONS, {"answers": [{"type": "predicate", "name": "prod", "probability": _NAN}]}, 1),
    (OPENAI_DECISIONS, {"answers": [{"type": "predicate", "name": "prod", "probability": 1.01}]}, 1),
    (OPENAI_DECISIONS, {"answers": [{"type": "predicate", "name": "prod", "probability": 0.4, "confidence": _INF}]}, 1),
    (OPENAI_DECISIONS, {"answers": [{"type": "predicate", "name": "prod", "probability": 10 ** 400}]}, 1),
    (OPENAI_DECISIONS, {"answers": [{"type": "score", "name": "sev", "score": 0.5,
                                     "probabilities": [{"label": "low", "probability": -0.2},
                                                       {"label": "high", "probability": 0.9}]}]}, 2),
    (OPENAI_DECISIONS, {"answers": [{"type": "score", "name": "sev", "score": _NAN}]}, 2),
    (OPENAI_DECISIONS, {"answers": [{"type": "refusal", "name": "route", "confidence": 1.5}]}, 0),  # refusal too
    # SystemOne wire: noul, confidence and probabilities maps.
    (SYSTEMONE, {"answers": {"prod": {"type": "noul", "noul": -_INF}}}, 1),
    (SYSTEMONE, {"answers": {"prod": {"type": "noul", "noul": 2.0}}}, 1),
    (SYSTEMONE, {"answers": {"route": {"type": "choice", "choice": "billing", "confidence": 3.0}}}, 0),
    (SYSTEMONE, {"answers": {"sev": {"type": "score", "score": 1.0, "probabilities": {"0": _NAN, "1": 0.9}}}}, 2),
    (SYSTEMONE, {"answers": {"sev": {"type": "score", "score": 1.0, "probabilities": {"0": 0.1, "1": 1.9}}}}, 2),
])
def test_out_of_range_or_non_finite_numbers_are_malformed(monkeypatch, protocol, body, question):
    """A Safety pre-screen thresholds these values: nothing outside finite [0, 1] may pass as a decision."""
    _route(monkeypatch, COPILOT if protocol == OPENAI_DECISIONS else FOUNDRY, body)
    result = decisions.decide("openai-compatible::x", "s", [QUESTIONS[question]], protocol=protocol)
    assert (result.ok, result.error_class, result.confidence) == (False, "malformed_response", None)


def test_boundary_probabilities_remain_valid(monkeypatch):
    _route(monkeypatch, COPILOT, {"answers": [{"type": "choice", "name": "route", "choice": "billing", "confidence": 1,
                                               "probabilities": [{"value": "billing", "probability": 1.0},
                                                                 {"value": "engineering", "probability": 0}]}]})
    result = decisions.decide("openai-compatible::x", "s", [QUESTIONS[0]], protocol=OPENAI_DECISIONS)
    assert result.ok and (result.label, result.confidence) == ("billing", 1.0)


def test_redirect_is_refused_not_followed(monkeypatch):
    seen = {}

    def post(url, **kwargs):
        seen.update(kwargs)
        return _Response(307, {}, {"location": "https://elsewhere.test/"})

    _route(monkeypatch, COPILOT, OPENAI_BODY)
    monkeypatch.setattr(requests, "post", post)
    result = decisions.decide("openai-compatible::gpt-6-luna-decisions", "s", QUESTIONS, protocol=OPENAI_DECISIONS)
    assert seen["allow_redirects"] is False
    assert (result.ok, result.error_class, result.status_code) == (False, "redirect_refused", 307)


def test_images_never_go_where_systemone_drops_them(monkeypatch):
    image = [{"media_type": "image/png", "data_base64": "AAAA"}]
    sent = _route(monkeypatch, {**COPILOT, "resolved_model": "microsoft-decision-1-1"}, SYSTEMONE_BODY)
    result = decisions.decide("openai-compatible::microsoft-decision-1-1", "s", QUESTIONS, images=image, protocol=SYSTEMONE)
    assert (result.ok, result.error_class, sent) == (False, "unsupported_input", [])
    sent = _route(monkeypatch, FOUNDRY, SYSTEMONE_BODY)
    assert decisions.decide("openai-compatible@azure-openai::decision-1-1", "s", QUESTIONS, images=image,
                            protocol=SYSTEMONE).ok and sent[0][2]["assets"]


@pytest.mark.parametrize("status,error_class", [
    (401, "auth"), (403, "access_denied"), (404, "model_unavailable"), (422, "invalid_request"),
    (400, "invalid_request"), (429, "rate_limited"), (503, "provider_unavailable"),
])
def test_http_failures_classify_without_raising(monkeypatch, status, error_class):
    _route(monkeypatch, FOUNDRY, {"detail": "x"}, status=status)
    result = decisions.decide("openai-compatible@azure-openai::decision-1-1", "s", QUESTIONS, protocol=SYSTEMONE)
    assert (result.ok, result.error_class, result.status_code) == (False, error_class, status)


def test_transport_policy_and_budget_refusals_classify(monkeypatch):
    from ouroboros.llm_attempt import ConnectionUnavailable
    from ouroboros.usage_accounting import BudgetExceeded

    _route(monkeypatch, COPILOT, OPENAI_BODY)
    monkeypatch.setattr(requests, "post", lambda *a, **k: (_ for _ in ()).throw(requests.Timeout("slow")))
    assert decisions.decide("openai-compatible::x", "s", QUESTIONS, protocol=OPENAI_DECISIONS).error_class == "timeout"
    monkeypatch.setattr("ouroboros.llm_probe._accounted_send",
                        lambda *a, **k: (_ for _ in ()).throw(BudgetExceeded("cap")))
    assert decisions.decide("openai-compatible::x", "s", QUESTIONS, protocol=OPENAI_DECISIONS).error_class == "not_dispatched"
    monkeypatch.setattr("ouroboros.llm_routing.resolve_target",
                        lambda *a, **k: (_ for _ in ()).throw(ConnectionUnavailable("azure-openai", "disabled")))
    assert decisions.decide("openai-compatible@azure-openai::x", "s", QUESTIONS).error_class == "not_configured"
    monkeypatch.setattr("ouroboros.llm_routing.resolve_target", lambda *a, **k: {"provider": "anthropic", "base_url": "u"})
    assert decisions.decide("anthropic::claude", "s", QUESTIONS).error_class == "unsupported_model"


def test_protocol_comes_from_route_metadata_and_is_cached(monkeypatch):
    decisions._PROTOCOL_CACHE.clear()
    reads = []

    def handler(request):
        reads.append(str(request.url))
        if "/openai/deployments" in request.url.path:
            assert request.headers["api-key"] == "k"
            return httpx.Response(200, json={"data": [{"id": "decision-1-1", "model": "Microsoft-Decision-1.1"}]})
        return httpx.Response(200, json={"data": [{"id": "gpt-6-luna-decisions", "supported_endpoints": ["/v1/decisions"]},
                                                  {"id": "gpt-6-luna", "supported_endpoints": ["/responses"]}]})

    real_client = httpx.Client
    clients = []

    def client(**kw):
        clients.append(kw)
        return real_client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "Client", client)
    assert decisions._metadata_protocol(FOUNDRY, 5) == SYSTEMONE
    assert decisions._metadata_protocol(FOUNDRY, 5) == SYSTEMONE
    assert decisions._metadata_protocol(COPILOT, 5) == OPENAI_DECISIONS
    assert decisions._metadata_protocol({**COPILOT, "resolved_model": "gpt-6-luna"}, 5) == ""
    assert len(reads) == 3  # the found Foundry protocol was served from cache
    assert all("trust_env" not in kw for kw in clients)  # the environment's proxy policy, as the catalog's

    _route(monkeypatch, {**COPILOT, "resolved_model": "gpt-6-luna"}, OPENAI_BODY)
    result = decisions.decide("openai-compatible::gpt-6-luna", "s", QUESTIONS)
    assert (result.ok, result.error_class) == (False, "unsupported_model")


@pytest.mark.parametrize("target", [COPILOT, FOUNDRY])
def test_protocol_cache_is_scoped_to_the_credential(monkeypatch, target):
    """Two accounts on one base URL never share metadata, and the cache never retains a raw key."""
    decisions._PROTOCOL_CACHE.clear()
    seen_keys = []
    model = target["resolved_model"]

    def handler(request):
        key = request.headers.get("api-key") or request.headers.get("authorization", "").removeprefix("Bearer ")
        seen_keys.append(key)
        if "/openai/deployments" in request.url.path:
            name = "Microsoft-Decision-1.1" if key == "account-a" else "gpt-6-luna"
            return httpx.Response(200, json={"data": [{"id": model, "model": name}]})
        endpoint = "/v1/systemone" if key == "account-a" else "/v1/decisions"
        return httpx.Response(200, json={"data": [{"id": model, "supported_endpoints": [endpoint]}]})

    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler)))
    first, second = {**target, "api_key": "account-a"}, {**target, "api_key": "account-b"}
    assert decisions._metadata_protocol(first, 5) == SYSTEMONE
    assert decisions._metadata_protocol(second, 5) == OPENAI_DECISIONS  # not account-a's cached answer
    assert decisions._metadata_protocol(first, 5) == SYSTEMONE
    assert decisions._metadata_protocol(second, 5) == OPENAI_DECISIONS
    assert seen_keys == ["account-a", "account-b"]  # each account read once, then served from its own entry
    assert len(decisions._PROTOCOL_CACHE) == 2
    assert not any(key in str(cache_key) for cache_key in decisions._PROTOCOL_CACHE for key in ("account-a", "account-b"))


def test_real_accounting_seam_settles_reported_usage(monkeypatch):
    """One physical attempt through the ordinary ledger, attributed to system:decide."""
    from ouroboros.usage_accounting import last_physical_attempt_capture

    monkeypatch.setattr("ouroboros.llm_routing.resolve_target", lambda model, settings=None: dict(FOUNDRY))
    monkeypatch.setattr(requests, "post", lambda url, **kw: _Response(200, SYSTEMONE_BODY, {"apim-request-id": "a"}))
    result = decisions.decide("openai-compatible@azure-openai::decision-1-1", "s", QUESTIONS, protocol=SYSTEMONE)
    assert result.ok, result
    capture = last_physical_attempt_capture()
    assert capture is not None and capture.state == "settled" and result.attempt_id == capture.attempt_id


def test_catalog_lists_decision_models_apart_from_chat(monkeypatch):
    import ouroboros.gateway.models as models_api

    monkeypatch.setattr(models_api, "load_settings", lambda: {
        "OPENAI_COMPATIBLE_API_KEY": "k", "OPENAI_COMPATIBLE_BASE_URL": "https://api.business.githubcopilot.com"})
    rows = [
        {"id": "gpt-6-luna", "name": "GPT-6 Luna", "supported_endpoints": ["/responses"]},
        {"id": "gpt-6-luna-decisions", "name": "GPT-6 Luna Decisions", "supported_endpoints": ["/v1/decisions"],
         "capabilities": {"type": "decisions"}},
        {"id": "microsoft-decision-1-1", "supported_endpoints": ["/v1/systemone"], "capabilities": {"type": "decisions"}},
        {"id": "dual", "supported_endpoints": ["/responses", "/v1/decisions"]},  # serves both: listed in each
        {"id": "text-embedding-3", "capabilities": {"type": "embeddings"}},
    ]

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, headers=None):
            return httpx.Response(200, json={"data": rows}, request=httpx.Request("GET", url))

    monkeypatch.setattr(models_api.httpx, "AsyncClient", _Client)
    monkeypatch.setattr("ouroboros.vision_routing.record_catalog_image_input", lambda *a, **k: None)
    payload = json.loads(asyncio.run(models_api.api_model_catalog(None)).body)
    assert [item["value"] for item in payload["items"]] == ["openai-compatible::dual", "openai-compatible::gpt-6-luna"]
    assert {item["value"]: item["decision_protocol"] for item in payload["decision_models"]} == {
        "openai-compatible::dual": OPENAI_DECISIONS,
        "openai-compatible::gpt-6-luna-decisions": OPENAI_DECISIONS,
        "openai-compatible::microsoft-decision-1-1": SYSTEMONE}
    assert all(item["modality"] == "decisions" for item in payload["decision_models"])


def test_a_decisions_body_is_no_chat_density_witness(monkeypatch):
    """Settled usage stays in the ledger; a body with no system/messages/tools teaches no chat density."""
    from types import SimpleNamespace

    import ouroboros.capability_evidence as evidence

    recorded = []
    monkeypatch.setattr(evidence, "record_token_density", lambda *a, **k: recorded.append(k))
    request = SimpleNamespace(provider="openai-compatible", model="m", prompt_tokens_bounded_estimate=1000,
                              prompt_tokens_estimate=1000, physical_context=None, drive_root=None,
                              max_completion_tokens=0, source="decide")
    evidence.observe_token_density(request, {"prompt_tokens": 900}, drive_root_resolver=lambda root: root)
    assert recorded == []
    evidence.observe_token_density(SimpleNamespace(**{**vars(request), "source": "main"}),
                                   {"prompt_tokens": 900}, drive_root_resolver=lambda root: root)
    assert len(recorded) == 1
