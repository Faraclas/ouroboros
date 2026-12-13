"""Connections in the Settings API, the model catalog and Provider Test (C5, C6).

GET masks row secrets and describes every connection in ``_meta.connections``; a
save validates the rows, rehydrates placeholders by (kind, name) and names the rows
that still point at a connection which cannot serve them. The catalog reads each
connection that can serve, so the same model on two keys is two entries; Provider
Test tests one named connection with that row's draft fields. Keys are fixtures.
"""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Any, Dict

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

import ouroboros.gateway.models as models_api
from ouroboros.llm import LLMClient
from ouroboros.provider_models import CONNECTIONS_KEY

BYOK = {"kind": "openrouter", "name": "byok", "label": "Claude credits", "api_key": "sk-or-v1-named-0123456789"}


@pytest.fixture()
def settings_client(tmp_path, monkeypatch):
    import server as srv

    on_disk: Dict[str, Any] = {"OPENROUTER_API_KEY": "sk-or-v1-builtin-0123456789", CONNECTIONS_KEY: [dict(BYOK)]}
    saved: Dict[str, Any] = {}

    def load():
        return copy.deepcopy(on_disk)

    def save(settings, *_a, **_k):
        saved.clear()
        saved.update(settings)
        on_disk.update(settings)

    gateway = srv._gateway_settings
    defaults = lambda settings: (dict(settings), False, [])  # noqa: E731
    for module in (gateway, srv):
        monkeypatch.setattr(module, "load_settings", load)
        monkeypatch.setattr(module, "save_settings", save, raising=False)
        monkeypatch.setattr(module, "_apply_settings_to_env", lambda *a, **k: None)
        monkeypatch.setattr(module, "apply_runtime_provider_defaults", defaults)
    monkeypatch.setattr(gateway, "_owner_read_settings_raw", load)
    monkeypatch.setattr(gateway, "_owner_settings_document", load)
    monkeypatch.setattr(gateway, "_owner_write_settings", save)
    app = Starlette(routes=[Route("/api/settings", endpoint=srv.api_settings_get, methods=["GET"]),
                            Route("/api/settings", endpoint=srv.api_settings_post, methods=["POST"])])
    app.state.drive_root = tmp_path
    app.state.repo_dir = tmp_path
    with TestClient(app) as client:
        yield client, on_disk, saved


def test_get_masks_row_secrets_and_describes_every_connection(settings_client):
    client, _on_disk, _saved = settings_client
    body = client.get("/api/settings").json()
    assert BYOK["api_key"] not in json.dumps(body)
    assert body[CONNECTIONS_KEY] == [{**BYOK, "api_key": "sk-or-v1..."}]
    meta = {row["id"]: row for row in body["_meta"]["connections"]}
    assert meta["openrouter@byok"] == {
        "kind": "openrouter", "name": "byok", "label": "Claude credits", "builtin": False, "enabled": True,
        "configured": True, "source": "settings", "id": "openrouter@byok", "display": "Claude credits"}
    assert meta["openrouter"]["display"] == "OpenRouter" and meta["openrouter"]["source"] == "settings"
    assert [row["id"] for row in body["_meta"]["connections"]][:2] == ["openrouter", "openrouter@byok"]


def test_reposting_the_masked_rows_keeps_the_saved_key(settings_client):
    client, on_disk, saved = settings_client
    rows = client.get("/api/settings").json()[CONNECTIONS_KEY]
    response = client.post("/api/settings", json={CONNECTIONS_KEY: rows + [
        {"kind": "anthropic", "name": "k2", "api_key": "sk-ant-typed-0123456789"}]})
    assert response.status_code == 200, response.text
    assert saved[CONNECTIONS_KEY] == [BYOK, {"kind": "anthropic", "name": "k2", "api_key": "sk-ant-typed-0123456789"}]
    assert "connection_references" not in response.json()


def test_a_malformed_row_is_refused_before_anything_is_saved(settings_client):
    client, on_disk, saved = settings_client
    response = client.post("/api/settings", json={CONNECTIONS_KEY: [{"kind": "openrouter", "name": "Bad Name"}]})
    assert response.status_code == 400 and "name must be" in response.json()["error"]
    assert saved == {} and on_disk[CONNECTIONS_KEY] == [BYOK]
    response = client.post("/api/settings", json={CONNECTIONS_KEY: [
        {"kind": "openrouter", "name": "default", "enabled": False, "api_key": "k"}]})
    assert response.status_code == 400 and "carries only kind, name, label and enabled" in response.json()["error"]


def test_the_save_names_rows_left_pointing_at_a_removed_connection(settings_client):
    client, on_disk, _saved = settings_client
    on_disk["OUROBOROS_MODEL"] = "openrouter@byok::anthropic/claude-opus-5.5"
    response = client.post("/api/settings", json={CONNECTIONS_KEY: []})
    assert response.status_code == 200, response.text
    assert response.json()["connection_references"] == [{
        "setting": "OUROBOROS_MODEL", "route": "openrouter@byok::anthropic/claude-opus-5.5",
        "connection": "openrouter@byok", "reason": "missing"}]


def _catalog(monkeypatch, settings):
    seen = []

    async def fake_openrouter(_client, api_key):
        seen.append(("openrouter", api_key))
        return [models_api._build_model_catalog_entry("openrouter", "Anthropic", "anthropic/claude-opus-5.5",
                                                      "Claude Opus 5.5", source="OpenRouter")]

    async def fake_compatible(_client, provider_id, label, api_key, base_url, **_kwargs):
        seen.append((provider_id, api_key, base_url))
        return [models_api._build_model_catalog_entry(provider_id, label, "llama-4", "llama-4")]

    monkeypatch.setattr(models_api, "load_settings", lambda: copy.deepcopy(settings))
    monkeypatch.setattr(models_api, "_subscription_model_catalog", lambda *_a: {"items": [], "errors": [], "model_sources": []})
    monkeypatch.setattr(models_api, "_fetch_openrouter_model_catalog", fake_openrouter)
    monkeypatch.setattr(models_api, "_fetch_openai_compatible_model_catalog", fake_compatible)
    response = asyncio.run(models_api.api_model_catalog(None))
    return json.loads(response.body.decode("utf-8")), seen


def test_the_catalog_lists_the_same_model_once_per_connection(monkeypatch):
    payload, seen = _catalog(monkeypatch, {
        "OPENROUTER_API_KEY": "builtin-key", CONNECTIONS_KEY: [
            dict(BYOK), {"kind": "openai-compatible", "name": "vllm", "base_url": "https://vllm.example/v1"},
            {"kind": "openrouter", "name": "off", "api_key": "off-key", "enabled": False}]})
    items = {item["value"]: item for item in payload["items"]}
    assert set(items) == {"anthropic/claude-opus-5.5", "openrouter@byok::anthropic/claude-opus-5.5",
                          "openai-compatible@vllm::llama-4"}
    named = items["openrouter@byok::anthropic/claude-opus-5.5"]
    assert {key: named[key] for key in ("provider", "provider_label", "provider_id", "label")} == {
        "provider": "openrouter@byok", "provider_label": "Claude credits",
        "provider_id": "openrouter@byok", "label": "Claude credits · Claude Opus 5.5"}
    assert items["anthropic/claude-opus-5.5"]["provider"] == "Anthropic"  # built-in items are unchanged
    assert sorted(seen) == sorted([("openrouter", "builtin-key"), ("openrouter", BYOK["api_key"]),
                                   ("openai-compatible", "", "https://vllm.example/v1")])  # its own /models
    from ouroboros.gateway.management_contracts import ModelCatalogResponse
    from ouroboros.gateway.schema import validate_ingress

    assert not validate_ingress(payload, ModelCatalogResponse)  # the published shape carries named items


def _provider_test(payload):
    class _Request:
        async def json(self):
            return payload

    response = asyncio.run(models_api.api_provider_test(_Request()))
    return response.status_code, json.loads(response.body.decode("utf-8"))


def test_provider_test_reaches_the_named_connection_with_its_draft(monkeypatch):
    probes = []

    def probe(self, model, *, settings, timeout=20.0):
        target = self._resolve_remote_target(model, settings=settings)
        probes.append((model, target["api_key"], target["connection"]))
        return {"ok": True, "status_code": 200, "exception_type": ""}

    saved = {"OPENROUTER_API_KEY": "builtin-key", "OUROBOROS_MODEL": "anthropic/claude-opus-5.5",
             CONNECTIONS_KEY: [{**BYOK, "enabled": False}]}
    monkeypatch.setattr(models_api, "load_settings", lambda: copy.deepcopy(saved))
    monkeypatch.setattr(LLMClient, "probe_provider_readiness", probe)
    # The saved, switched-off key: an explicit Test still reaches it; a placeholder keeps the saved value.
    assert _provider_test({"provider_id": "openrouter", "connection": "byok",
                           "overrides": {"api_key": "sk-or-v1..."}}) == (200, {"ok": True})
    # A draft row not saved yet is tested from its fields alone.
    assert _provider_test({"provider_id": "openrouter", "connection": "fresh",
                           "overrides": {"api_key": "draft-key"}}) == (200, {"ok": True})
    # Without a connection the built-in key is tested, as before.
    assert _provider_test({"provider_id": "openrouter"}) == (200, {"ok": True})
    assert probes == [("openrouter@byok::anthropic/claude-opus-5.5", BYOK["api_key"], "byok"),
                      ("openrouter@fresh::anthropic/claude-opus-5.5", "draft-key", "fresh"),
                      ("anthropic/claude-opus-5.5", "builtin-key", "")]
    assert saved[CONNECTIONS_KEY][0]["enabled"] is False  # nothing is saved


@pytest.mark.parametrize("payload,fragment", [
    ({"provider_id": "openrouter", "connection": "Bad Name"}, "connection must be"),
    ({"provider_id": "openrouter", "connection": "byok", "overrides": {"OPENROUTER_API_KEY": "k"}},
     "unsupported override keys"),
    ({"provider_id": "minimax", "connection": "cn", "overrides": {"api_key": "k", "region": "mars"}},
     "unknown MiniMax region"),
])
def test_provider_test_refuses_a_malformed_connection_request(monkeypatch, payload, fragment):
    monkeypatch.setattr(models_api, "load_settings", lambda: {})
    monkeypatch.setattr(LLMClient, "probe_provider_readiness", lambda *a, **k: pytest.fail("must not probe"))
    status, body = _provider_test(payload)
    assert status == 400 and fragment in body["error"]


def test_review_model_warning_reads_a_named_route_by_its_native_id(monkeypatch):
    from ouroboros.gateway import settings as gateway_settings

    monkeypatch.setattr(LLMClient, "openrouter_context_length", classmethod(lambda cls, *_a, **_k: 0))
    monkeypatch.setattr(LLMClient, "_CAPABILITIES_FETCH_OK", True)
    monkeypatch.setattr(LLMClient, "_CONTEXT_LENGTH_CACHE", {"anthropic/claude-opus-5.5": 1000000})
    assert gateway_settings._unrecognised_review_models(
        ["openrouter@byok::anthropic/claude-opus-5.5", "openrouter::anthropic/claude-opus-5.5"]) == []
    assert gateway_settings._unrecognised_review_models(["openrouter@byok::anthropic/claude-opus-5"]) == [
        "openrouter@byok::anthropic/claude-opus-5"]  # the twin: a truncated id is still named


def test_anthropic_custom_base_url_routing_catalog_and_capability():
    from ouroboros.llm_routing import resolve_target
    from ouroboros.provider_models import ANTHROPIC_BASE_URL, capability_base_url, resolve_anthropic_base_url

    assert resolve_anthropic_base_url("") == ANTHROPIC_BASE_URL
    assert resolve_anthropic_base_url("https://foundry.example/anthropic/v1/messages") == "https://foundry.example/anthropic/v1"

    settings = {
        "ANTHROPIC_API_KEY": "sk-ant-builtin",
        CONNECTIONS_KEY: [{
            "kind": "anthropic",
            "name": "azure-anthropic",
            "label": "Azure-Anthropic",
            "api_key": "sk-ant-azure",
            "base_url": "https://foundry.example/anthropic/v1/messages",
        }],
    }
    target = resolve_target("anthropic@azure-anthropic::claude-sonnet-4-5", settings)
    assert target["base_url"] == "https://foundry.example/anthropic/v1"
    assert target["api_key"] == "sk-ant-azure"
    assert capability_base_url("anthropic::claude-sonnet-4-5", settings) == ""
    assert capability_base_url("anthropic@azure-anthropic::claude-sonnet-4-5", settings) == "https://foundry.example/anthropic/v1"

    seen = []

    class _FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"data": [{"id": "claude-sonnet-4-5", "display_name": "Claude Sonnet 4.5"}]}

    class _FakeClient:
        async def get(self, url, headers=None):
            seen.append((url, headers))
            return _FakeResp()

    loader = dict(models_api._provider_specs(settings))["anthropic@azure-anthropic"]
    items = asyncio.run(loader(_FakeClient()))
    assert seen == [("https://foundry.example/anthropic/v1/models", {
        "x-api-key": "sk-ant-azure",
        "anthropic-version": "2023-06-01",
    })]
    assert items[0]["value"] == "anthropic@azure-anthropic::claude-sonnet-4-5"


def test_discover_provider_test_model_skips_non_chat_models(monkeypatch):
    settings = {
        CONNECTIONS_KEY: [{
            "kind": "openai-compatible",
            "name": "azure-oaic",
            "base_url": "https://foundry.example/openai/v1",
            "api_key": "k",
        }],
    }

    async def fake_compatible(_client, provider_id, label, _api_key, _base_url, **_kwargs):
        return [
            models_api._build_model_catalog_entry(provider_id, label, "dall-e-3-3.0", "dall-e-3-3.0"),
            models_api._build_model_catalog_entry(provider_id, label, "text-embedding-3-large", "text-embedding-3-large"),
            models_api._build_model_catalog_entry(provider_id, label, "gpt-5.2", "gpt-5.2"),
        ]

    monkeypatch.setattr(models_api, "_fetch_openai_compatible_model_catalog", fake_compatible)
    assert models_api._discover_provider_test_model("openai-compatible@azure-oaic", settings) == "openai-compatible@azure-oaic::gpt-5.2"


def test_azure_foundry_deployment_discovery_splits_by_protocol_and_filters_non_chat(monkeypatch):
    deployments_payload = {
        "data": [
            {"id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "status": "succeeded"},
            {"id": "gpt-6.2-astra-2", "model": "gpt-6.2-astra", "status": "succeeded"},
            {"id": "gpt-6-luna", "model": "gpt-6-luna", "status": "succeeded"},
            {"id": "decision-1-1", "model": "Microsoft-Decision-1.1", "status": "succeeded"},
            {"id": "claude-opus-5-5", "model": "claude-opus-5-5", "status": "succeeded"},
            {"id": "claude-haiku-5-5", "model": "claude-haiku-5-5", "status": "succeeded"},
            {"id": "pending-deploy", "model": "gpt-6.2-sol", "status": "running"},
        ]
    }
    models_payload = {
        "data": [
            {"id": "gpt-6.2-sol", "capabilities": {"chat_completion": True}},
            {"id": "gpt-6.2-astra", "capabilities": {"chat_completion": True}},
            {"id": "gpt-6-luna", "capabilities": {"chat_completion": True}},
            {"id": "Microsoft-Decision-1.1", "capabilities": {"chat_completion": False}},
            {"id": "unprovisioned-base-model", "capabilities": {"chat_completion": True}},
            {"id": "claude-opus-5-5", "capabilities": {"chat_completion": True}},
        ]
    }
    recorded_image_calls = []

    def fake_record_image(provider, base_url, rows, *, source, api_key=""):
        recorded_image_calls.append((provider, base_url, [r["id"] for r in rows], source))

    monkeypatch.setattr("ouroboros.vision_routing.record_catalog_image_input", fake_record_image)

    class _Resp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def raise_for_status(self):
            if self.status_code >= 400:
                import httpx

                req = httpx.Request("GET", "https://example.test")
                raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=req, response=self)

        def json(self):
            return self._payload

    seen = []

    class _Client:
        async def get(self, url, headers=None):
            seen.append((url, headers))
            if "/openai/deployments" in url:
                return _Resp(200, deployments_payload)
            if "/openai/v1/models" in url:
                return _Resp(200, models_payload)
            raise AssertionError(f"Unexpected URL: {url}")

    settings = {
        CONNECTIONS_KEY: [
            {
                "kind": "openai-compatible",
                "name": "azure-openai",
                "label": "azure-openai",
                "base_url": "https://elias-foundry.openai.azure.com/openai/v1",
                "api_key": "az-openai-key",
            },
            {
                "kind": "anthropic",
                "name": "azure-anthropic",
                "label": "azure-anthropic",
                "base_url": "https://elias-foundry.services.ai.azure.com/anthropic/v1",
                "api_key": "az-anthropic-key",
            },
        ]
    }
    specs = dict(models_api._provider_specs(settings, record_image_input=True))
    openai_items = asyncio.run(specs["openai-compatible@azure-openai"](_Client()))
    anthropic_items = asyncio.run(specs["anthropic@azure-anthropic"](_Client()))

    assert [item["value"] for item in openai_items if item.get("modality") != "decisions"] == [
        "openai-compatible@azure-openai::gpt-6.2-sol",
        "openai-compatible@azure-openai::gpt-6.2-astra-2",
        "openai-compatible@azure-openai::gpt-6-luna",
    ]
    # Decisions-API deployments stay discoverable with their modality and wire protocol.
    assert [(item["value"], item["decision_protocol"]) for item in openai_items if item.get("modality") == "decisions"] == [
        ("openai-compatible@azure-openai::gpt-6-luna", "openai_decisions"),
        ("openai-compatible@azure-openai::decision-1-1", "systemone"),
    ]
    assert [item["value"] for item in anthropic_items] == [
        "anthropic@azure-anthropic::claude-opus-5-5",
        "anthropic@azure-anthropic::claude-haiku-5-5",
    ]
    assert ("https://elias-foundry.openai.azure.com/openai/deployments?api-version=2023-03-15-preview",
            {"api-key": "az-openai-key"}) in seen
    assert ("https://elias-foundry.services.ai.azure.com/openai/deployments?api-version=2023-03-15-preview",
            {"api-key": "az-anthropic-key"}) in seen
    assert recorded_image_calls == [
        ("openai-compatible", "https://elias-foundry.openai.azure.com/openai/v1",
         ["gpt-6.2-sol", "gpt-6.2-astra-2", "gpt-6-luna"], "the OpenAI Compatible /models catalog"),
    ]


def test_azure_foundry_discovery_fallback_and_auth_errors():
    import httpx

    class _Resp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def raise_for_status(self):
            if self.status_code >= 400:
                req = httpx.Request("GET", "https://example.test")
                raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=req, response=self)

        def json(self):
            return self._payload

    # Missing /openai/v1 path does not falsely use /openai/deployments.
    seen_missing_suffix = []

    class _MissingSuffixClient:
        async def get(self, url, headers=None):
            seen_missing_suffix.append(url)
            return _Resp(404, {})

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(models_api._fetch_openai_compatible_model_catalog(
            _MissingSuffixClient(), "openai-compatible", "OpenAI Compatible", "k", "https://my.openai.azure.com/",
        ))
    assert seen_missing_suffix == ["https://my.openai.azure.com/models"]

    # 404 on /openai/deployments falls back to /openai/v1/models; 401 raises immediately.
    seen_404 = []

    class _FallbackClient:
        async def get(self, url, headers=None):
            seen_404.append(url)
            if "/openai/deployments" in url:
                return _Resp(404, {})
            return _Resp(200, {"data": [{"id": "fallback-model"}, {"id": "Microsoft-Decision-1.1",
                                                                  "capabilities": {"chat_completion": False}}]})

    fallback_items = asyncio.run(models_api._fetch_openai_compatible_model_catalog(
        _FallbackClient(), "openai-compatible", "OpenAI Compatible", "k", "https://my.openai.azure.com/openai/v1",
    ))
    assert [i["id"] for i in fallback_items] == ["fallback-model"]
    assert seen_404 == [
        "https://my.openai.azure.com/openai/deployments?api-version=2023-03-15-preview",
        "https://my.openai.azure.com/openai/v1/models",
    ]

    class _AuthFailClient:
        async def get(self, url, headers=None):
            return _Resp(401, {})

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        asyncio.run(models_api._fetch_anthropic_model_catalog(
            _AuthFailClient(), "bad-key", base_url="https://my.services.ai.azure.com/anthropic/v1",
        ))
    assert exc_info.value.response.status_code == 401


def test_provider_test_custom_endpoint_uses_live_catalog_and_allows_auth_only(monkeypatch):
    import httpx

    probes = []

    def fake_probe(self, model, *, settings, timeout=20.0):
        probes.append(model)
        return {"ok": True, "status_code": 200, "exception_type": ""}

    monkeypatch.setattr(LLMClient, "probe_provider_readiness", fake_probe)

    # 1. Custom Anthropic endpoint without an assigned role discovers from its catalog instead of claude-sonnet-4-6.
    settings_anthropic = {
        CONNECTIONS_KEY: [{
            "kind": "anthropic",
            "name": "azure-anthropic",
            "base_url": "https://elias-foundry.services.ai.azure.com/anthropic/v1",
            "api_key": "az-key",
        }],
    }

    async def fake_anthropic_catalog(_client, _api_key, **_kwargs):
        return [models_api._build_model_catalog_entry("anthropic", "Anthropic", "claude-haiku-5-5", "claude-haiku-5-5")]

    monkeypatch.setattr(models_api, "_fetch_anthropic_model_catalog", fake_anthropic_catalog)
    monkeypatch.setattr(models_api, "load_settings", lambda: copy.deepcopy(settings_anthropic))
    assert _provider_test({"provider_id": "anthropic", "connection": "azure-anthropic"}) == (200, {"ok": True})
    assert probes == ["anthropic@azure-anthropic::claude-haiku-5-5"]

    # 2. Custom OpenAI-compatible endpoint with 200 OK catalog and 0 chat models passes auth-only without probing.
    probes.clear()
    settings_empty = {
        CONNECTIONS_KEY: [{
            "kind": "openai-compatible",
            "name": "azure-openai",
            "base_url": "https://elias-foundry.openai.azure.com/openai/v1",
            "api_key": "az-key",
        }],
    }

    async def fake_empty_catalog(_client, _pid, _label, _key, _url, **_kwargs):
        return []

    monkeypatch.setattr(models_api, "_fetch_openai_compatible_model_catalog", fake_empty_catalog)
    monkeypatch.setattr(models_api, "load_settings", lambda: copy.deepcopy(settings_empty))
    assert _provider_test({"provider_id": "openai-compatible", "connection": "azure-openai"}) == (200, {"ok": True})
    assert probes == []

    # 3. 401 on catalog discovery surfaces as Invalid key.
    async def fake_401_catalog(_client, _pid, _label, _key, _url, **_kwargs):
        req = httpx.Request("GET", "https://elias-foundry.openai.azure.com/openai/deployments")
        resp = httpx.Response(401, request=req)
        raise httpx.HTTPStatusError("Unauthorized", request=req, response=resp)

    monkeypatch.setattr(models_api, "_fetch_openai_compatible_model_catalog", fake_401_catalog)
    assert _provider_test({"provider_id": "openai-compatible", "connection": "azure-openai"}) == (
        200, {"ok": False, "error": "Invalid key"},
    )

    # 4. Generic non-Azure OpenAI-compatible with api_key and empty catalog does not falsely certify the key.
    settings_generic = {
        CONNECTIONS_KEY: [{
            "kind": "openai-compatible",
            "name": "generic-proxy",
            "base_url": "https://proxy.example/v1",
            "api_key": "wrong-key",
        }],
    }
    monkeypatch.setattr(models_api, "_fetch_openai_compatible_model_catalog", fake_empty_catalog)
    monkeypatch.setattr(models_api, "load_settings", lambda: copy.deepcopy(settings_generic))
    assert _provider_test({"provider_id": "openai-compatible", "connection": "generic-proxy"}) == (
        200, {"ok": False, "error": "Model unavailable"},
    )

    # 5. Custom Anthropic proxy returning 404 on /models falls back to probing the maintained default Claude model.
    probes.clear()

    async def fake_anthropic_404(_client, _api_key, **_kwargs):
        req = httpx.Request("GET", "https://proxy.example/anthropic/v1/models")
        resp = httpx.Response(404, request=req)
        raise httpx.HTTPStatusError("Not Found", request=req, response=resp)

    monkeypatch.setattr(models_api, "_fetch_anthropic_model_catalog", fake_anthropic_404)
    monkeypatch.setattr(models_api, "load_settings", lambda: copy.deepcopy(settings_anthropic))
    assert _provider_test({"provider_id": "anthropic", "connection": "azure-anthropic"}) == (200, {"ok": True})
    expected_default = models_api.parse_model_route(str(models_api.DIRECT_PROVIDER_DEFAULTS["anthropic"]["main"])).model.strip()
    assert probes == [f"anthropic@azure-anthropic::{expected_default}"]

