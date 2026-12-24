"""Tests for Step 5 model-catalog capability discovery, refresh, contracts and /api/state surfacing."""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import types
from typing import get_type_hints

from starlette.applications import Starlette
from starlette.testclient import TestClient

import ouroboros.gateway.models as model_catalog_api
import ouroboros.gateway.state as gateway_state
from ouroboros.gateway import management_contracts
from ouroboros.gateway.endpoint_index import HTTP_ENDPOINTS, HTTP_SHAPES
from ouroboros.gateway.router import collect_routes
from ouroboros.gateway.schema import contract_document, validate_ingress
from tests.test_gateway_parity import _js_typedef_fields


class _Response:
    def __init__(self, payload, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_copilot_catalog_sends_version_header_and_extracts_capabilities():
    captured = {}

    class Client:
        async def get(self, url, **kwargs):
            captured["url"] = url
            captured["headers"] = kwargs.get("headers") or {}
            return _Response({
                "data": [{
                    "id": "claude-opus-5.5",
                    "name": "Claude Opus 5.5",
                    "supported_endpoints": ["/chat/completions", "/responses"],
                    "capabilities": {
                        "type": "chat",
                        "limits": {
                            "max_context_window_tokens": 1000000,
                            "max_prompt_tokens": 983040,
                            "max_output_tokens": 65536,
                        },
                        "supports": {
                            "reasoning_effort": ["low", "medium", "high", "max"],
                        },
                    },
                    "billing": {
                        "token_prices": {
                            "default": {"max_prompt_tokens": 200000},
                            "long_context": {"max_prompt_tokens": 983040},
                        },
                    },
                }],
            })

    models = asyncio.run(model_catalog_api._fetch_openai_compatible_model_catalog(
        Client(), "openai-compatible", "GitHub Copilot", "ghu_secret", "https://api.githubcopilot.com",
    ))

    assert captured["url"] == "https://api.githubcopilot.com/models"
    assert captured["headers"].get("X-GitHub-Api-Version") == "2026-08-01"
    assert len(models) == 1
    item = models[0]
    assert item["context_window"] == 1000000
    assert item["max_input_tokens"] == 983040
    assert item["max_output_tokens"] == 65536
    assert item["pricing_tiers"] == {"default": 200000, "long_context": 983040}
    assert item["reasoning_efforts"] == ["low", "medium", "high", "max"]
    assert item["reasoning_off_supported"] is False
    assert item["capability_source"] == "copilot_catalog"


def test_generic_openai_compatible_never_sends_copilot_version_header():
    captured = {}

    class Client:
        async def get(self, url, **kwargs):
            captured["headers"] = kwargs.get("headers") or {}
            return _Response({"data": [{"id": "llama-3.3"}]})

    models = asyncio.run(model_catalog_api._fetch_openai_compatible_model_catalog(
        Client(), "openai-compatible", "OpenAI Compatible", "sk-local", "https://local.example/v1",
    ))

    assert len(models) == 1
    assert "X-GitHub-Api-Version" not in captured["headers"]
    assert "capability_source" not in models[0]


def test_foundry_passive_get_reads_cached_catalog_without_network_or_probes(monkeypatch, tmp_path):
    cached_doc = {
        "origin": "https://viper-foundry.services.ai.azure.com",
        "listing_complete": True,
        "observed_at": "2026-12-15T12:00:00Z",
        "deployments": {
            "gpt-6.2-sol": {
                "id": "gpt-6.2-sol",
                "model": "gpt-6.2-sol",
                "publisher": "openai",
                "status": "succeeded",
                "context_window": 400000,
                "max_input_tokens": 350000,
                "max_output_tokens": 128000,
                "reasoning_efforts": ["low", "medium", "high"],
                "reasoning_off_supported": False,
                "capability_source": "foundry_registry+probe",
                "observed_at": "2026-12-15T12:00:00Z",
            },
            "claude-opus-5.5": {
                "id": "claude-opus-5.5",
                "model": "claude-opus-5.5",
                "publisher": "anthropic",
                "status": "succeeded",
                "context_window": 200000,
                "max_output_tokens": 32000,
                "reasoning_efforts": ["low", "medium", "high", "max"],
                "reasoning_off_supported": True,
                "capability_source": "foundry_registry+probe",
            },
            "gpt-6-luna": {
                "id": "gpt-6-luna",
                "model": "gpt-6-luna",
                "publisher": "openai",
                "status": "succeeded",
                "context_window": 128000,
                "capability_source": "foundry_registry",
            },
        },
    }

    import ouroboros.foundry_model_catalog as fmc

    monkeypatch.setattr(fmc, "read_cached_foundry_catalog", lambda root, origin: cached_doc if origin == cached_doc["origin"] else None)

    def _forbidden_ensure(*_args, **_kwargs):
        raise AssertionError("ensure_foundry_origin_cataloged must not run when cached catalog exists")

    monkeypatch.setattr(fmc, "ensure_foundry_origin_cataloged", _forbidden_ensure)

    class FailClient:
        async def get(self, url, **_kwargs):
            raise AssertionError(f"passive cached read must make zero network calls, got {url}")

    openai_items = asyncio.run(model_catalog_api._fetch_openai_compatible_model_catalog(
        FailClient(), "openai-compatible", "Azure OpenAI", "az-key",
        "https://viper-foundry.services.ai.azure.com/openai/v1", drive_root=tmp_path, use_cache=True,
    ))
    anth_items = asyncio.run(model_catalog_api._fetch_anthropic_model_catalog(
        FailClient(), "az-key", base_url="https://viper-foundry.services.ai.azure.com/anthropic/v1",
        drive_root=tmp_path, use_cache=True,
    ))

    openai_chat = [i for i in openai_items if i.get("modality") != "decisions"]
    assert {i["id"] for i in openai_chat} == {"gpt-6.2-sol", "gpt-6-luna"}
    sol = next(i for i in openai_chat if i["id"] == "gpt-6.2-sol")
    assert sol["context_window"] == 400000
    assert sol["max_input_tokens"] == 350000
    assert sol["max_output_tokens"] == 128000
    assert sol["reasoning_efforts"] == ["low", "medium", "high"]
    assert sol["reasoning_off_supported"] is False
    assert sol["capability_source"] == "foundry_registry+probe"
    assert sol["observed_at"] == "2026-12-15T12:00:00Z"

    assert [i["id"] for i in anth_items] == ["claude-opus-5.5"]
    opus = anth_items[0]
    assert opus["context_window"] == 200000
    assert opus["max_output_tokens"] == 32000
    assert opus["reasoning_efforts"] == ["low", "medium", "high", "max"]
    assert opus["reasoning_off_supported"] is True
    assert opus["observed_at"] == "2026-12-15T12:00:00Z"


def test_foundry_passive_get_is_readonly_and_overlays_partial_lazy_cache(monkeypatch, tmp_path):
    import ouroboros.foundry_model_catalog as fmc
    import ouroboros.vision_routing as vision_routing

    def _forbidden_ensure(*_args, **_kwargs):
        raise AssertionError("passive GET /api/model-catalog must never write foundry_catalog")

    monkeypatch.setattr(fmc, "ensure_foundry_origin_cataloged", _forbidden_ensure)
    recorded_vision = []
    monkeypatch.setattr(
        vision_routing, "record_catalog_image_input",
        lambda provider_id, api_root, rows, **kw: recorded_vision.append((provider_id, api_root, rows)),
    )

    # Partial cache (listing_complete=False) from lazy single-model discovery of model A only.
    partial_doc = {
        "origin": "https://partial-foundry.services.ai.azure.com",
        "listing_complete": False,
        "observed_at": "2026-12-15T13:00:00Z",
        "deployments": {
            "gpt-6.2-sol": {
                "id": "gpt-6.2-sol",
                "model": "gpt-6.2-sol",
                "publisher": "openai",
                "status": "succeeded",
                "context_window": 400000,
                "max_output_tokens": 128000,
                "reasoning_efforts": ["low", "medium", "high"],
                "reasoning_off_supported": False,
                "capability_source": "foundry_registry+probe",
            },
            "claude-opus-5.5": {
                "id": "claude-opus-5.5",
                "model": "claude-opus-5.5",
                "publisher": "anthropic",
                "status": "succeeded",
                "context_window": 200000,
                "reasoning_efforts": ["low", "medium", "high", "max"],
                "capability_source": "foundry_registry+probe",
            },
        },
    }

    class LiveFoundryClient:
        async def get(self, url, **_kwargs):
            if "/openai/deployments" in url:
                return _Response({
                    "data": [
                        {"id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "status": "succeeded"},
                        {"id": "gpt-6-luna", "model": "gpt-6-luna", "status": "succeeded"},
                        {"id": "decision-1-1", "model": "Microsoft-Decision-1.1", "status": "succeeded"},
                        {"id": "claude-opus-5.5", "model": "claude-opus-5.5", "status": "succeeded"},
                        {"id": "claude-sonnet-5.5", "model": "claude-sonnet-5.5", "status": "succeeded"},
                    ],
                })
            if "/openai/v1/models" in url:
                return _Response({
                    "data": [
                        {"id": "gpt-6.2-sol", "capabilities": {"chat_completion": True, "vision": True}},
                        {"id": "gpt-6-luna", "capabilities": {"chat_completion": True}},
                    ],
                })
            raise AssertionError(f"unexpected URL {url}")

    # 1) Cache miss: strictly read-only live discovery + vision metadata preserved + unprobed marker.
    monkeypatch.setattr(fmc, "read_cached_foundry_catalog", lambda _root, _origin: None)
    miss_items = asyncio.run(model_catalog_api._fetch_openai_compatible_model_catalog(
        LiveFoundryClient(), "openai-compatible", "Azure OpenAI", "az-key",
        "https://partial-foundry.services.ai.azure.com/openai/v1",
        record_image_input=True, drive_root=tmp_path, use_cache=True,
    ))
    miss_chat = {i["id"]: i for i in miss_items if i.get("modality") != "decisions"}
    miss_decisions = {i["id"]: i for i in miss_items if i.get("modality") == "decisions"}
    assert set(miss_chat) == {"gpt-6.2-sol", "gpt-6-luna"}
    assert miss_chat["gpt-6.2-sol"]["capability_source"] == "foundry_catalog_unprobed"
    assert miss_chat["gpt-6-luna"]["capability_source"] == "foundry_catalog_unprobed"
    assert "decision-1-1" in miss_decisions
    assert len(recorded_vision) == 1
    assert {r["id"] for r in recorded_vision[0][2]} == {"gpt-6.2-sol", "gpt-6-luna"}

    # 2) Partial cache (listing_complete=False): overlays cached model A onto live list so sibling B + decision-1-1 stay visible!
    monkeypatch.setattr(fmc, "read_cached_foundry_catalog", lambda _root, _origin: partial_doc)
    merged_openai = asyncio.run(model_catalog_api._fetch_openai_compatible_model_catalog(
        LiveFoundryClient(), "openai-compatible", "Azure OpenAI", "az-key",
        "https://partial-foundry.services.ai.azure.com/openai/v1",
        record_image_input=True, drive_root=tmp_path, use_cache=True,
    ))
    chat_by_id = {i["id"]: i for i in merged_openai if i.get("modality") != "decisions"}
    dec_by_id = {i["id"]: i for i in merged_openai if i.get("modality") == "decisions"}
    assert set(chat_by_id) == {"gpt-6.2-sol", "gpt-6-luna"}
    assert "decision-1-1" in dec_by_id
    assert chat_by_id["gpt-6.2-sol"]["context_window"] == 400000
    assert chat_by_id["gpt-6.2-sol"]["reasoning_efforts"] == ["low", "medium", "high"]
    assert chat_by_id["gpt-6.2-sol"]["capability_source"] == "foundry_registry+probe"
    assert chat_by_id["gpt-6-luna"]["capability_source"] == "foundry_catalog_unprobed"

    merged_anth = asyncio.run(model_catalog_api._fetch_anthropic_model_catalog(
        LiveFoundryClient(), "az-key",
        base_url="https://partial-foundry.services.ai.azure.com/anthropic/v1",
        drive_root=tmp_path, use_cache=True,
    ))
    anth_by_id = {i["id"]: i for i in merged_anth}
    assert set(anth_by_id) == {"claude-opus-5.5", "claude-sonnet-5.5"}
    assert anth_by_id["claude-opus-5.5"]["reasoning_efforts"] == ["low", "medium", "high", "max"]
    assert anth_by_id["claude-sonnet-5.5"]["capability_source"] == "foundry_catalog_unprobed"


def test_onboarding_preview_passes_use_cache_false(monkeypatch, tmp_path):
    import ouroboros.foundry_model_catalog as fmc

    monkeypatch.setattr(fmc, "read_cached_foundry_catalog", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not touch cache")))
    monkeypatch.setattr(fmc, "ensure_foundry_origin_cataloged", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not mutate cache")))

    captured = {}

    async def fake_fetch(client, pid, label, api_key, base_url, **kwargs):
        captured.update(kwargs)
        return [model_catalog_api._build_model_catalog_entry(pid, label, "gpt-6.2-sol", "gpt-6.2-sol")]

    monkeypatch.setattr(model_catalog_api, "_fetch_openai_compatible_model_catalog", fake_fetch)
    app = Starlette(routes=collect_routes(data_dir=tmp_path))
    app.state.drive_root = tmp_path
    with TestClient(app) as client:
        resp = client.post("/api/openai-compatible/models", json={
            "baseUrl": "https://draft.services.ai.azure.com/openai/v1", "apiKey": "draft-key",
        })
    assert resp.status_code == 200
    assert resp.json() == {"models": ["gpt-6.2-sol"]}
    assert captured.get("use_cache") is False


def test_post_model_catalog_refresh_endpoint(monkeypatch, tmp_path):
    refresh_calls = []
    import ouroboros.foundry_model_catalog as fmc

    def _refresh(drive_root, *, settings, connection="", model="", probe_thinking=True, force_probe=False, **_kwargs):
        refresh_calls.append({
            "drive_root": pathlib.Path(drive_root),
            "connection": connection,
            "model": model,
            "probe_thinking": probe_thinking,
            "force_probe": force_probe,
        })
        return {"ok": True, "updated": 2, "probed": 2, "origins": ["https://viper.services.ai.azure.com"]}

    monkeypatch.setattr(fmc, "refresh_foundry_catalog", _refresh)
    monkeypatch.setattr(model_catalog_api, "load_settings", lambda: {})
    monkeypatch.setattr(model_catalog_api, "_subscription_model_catalog",
                        lambda _s, _p: {"items": [], "errors": [], "model_sources": []})
    monkeypatch.setattr(model_catalog_api, "_provider_specs", lambda *_a, **_k: [
        ("openai-compatible@azure-openai", lambda _c: asyncio.sleep(0, result=[{
            "provider_id": "openai-compatible@azure-openai",
            "provider": "openai-compatible@azure-openai",
            "id": "gpt-6.2-sol",
            "name": "gpt-6.2-sol",
            "value": "openai-compatible@azure-openai::gpt-6.2-sol",
            "label": "Azure OpenAI · gpt-6.2-sol",
            "context_window": 400000,
            "reasoning_efforts": ["low", "medium", "high"],
            "capability_source": "foundry_registry+probe",
        }])),
    ])

    app = Starlette(routes=collect_routes(data_dir=tmp_path))
    app.state.drive_root = tmp_path
    with TestClient(app) as client:
        # Cross-origin POST is rejected with 403 cross_origin_forbidden and zero dispatch/write.
        cross_origin = client.post(
            "/api/model-catalog/refresh", json={}, headers={"Origin": "https://evil.example"},
        )
        null_origin = client.post(
            "/api/model-catalog/refresh", json={}, headers={"Origin": "null"},
        )
        cross_site = client.post(
            "/api/model-catalog/refresh", json={}, headers={"Sec-Fetch-Site": "cross-site"},
        )
        # Missing application/json content-type or malformed / non-object JSON -> 400 invalid_request_body.
        missing_ct = client.post("/api/model-catalog/refresh")
        wrong_ct = client.post(
            "/api/model-catalog/refresh", content="{}", headers={"Content-Type": "text/plain"},
        )
        bad_json = client.post(
            "/api/model-catalog/refresh", content="{bad", headers={"Content-Type": "application/json"},
        )
        non_dict = client.post("/api/model-catalog/refresh", json=["not-an-object"])
        assert refresh_calls == []

        resp = client.post("/api/model-catalog/refresh", json={
            "probe_thinking": True, "force_probe": True, "connection": "azure-openai", "model": "gpt-6.2-sol",
        })
        bad = client.post("/api/model-catalog/refresh", json={"probe_thinking": "yes"})
        empty_obj = client.post("/api/model-catalog/refresh", json={})

    for forbidden in (cross_origin, null_origin, cross_site):
        assert forbidden.status_code == 403
        assert forbidden.json()["reason_code"] == "cross_origin_forbidden"
    for invalid in (missing_ct, wrong_ct, bad_json, non_dict):
        assert invalid.status_code == 400
        assert invalid.json()["reason_code"] == "invalid_request_body"

    assert resp.status_code == 200
    body = resp.json()
    assert not validate_ingress(body, management_contracts.ModelCatalogRefreshResponse)
    assert body["refresh_summary"]["probed"] == 2
    assert body["items"][0]["reasoning_efforts"] == ["low", "medium", "high"]
    assert refresh_calls[0] == {
        "drive_root": tmp_path,
        "connection": "azure-openai",
        "model": "gpt-6.2-sol",
        "probe_thinking": True,
        "force_probe": True,
    }
    assert bad.status_code == 400
    assert empty_obj.status_code == 200
    assert refresh_calls[1]["probe_thinking"] is True
    assert refresh_calls[1]["force_probe"] is False

    # OSError / TimeoutError from refresh_foundry_catalog degrades to honest refresh_summary instead of 500.
    monkeypatch.setattr(fmc, "refresh_foundry_catalog", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")))
    with TestClient(app) as client:
        err_resp = client.post("/api/model-catalog/refresh", json={})
    assert err_resp.status_code == 200
    err_summary = err_resp.json()["refresh_summary"]
    assert err_summary["ok"] is False
    assert err_summary["saved"] is False
    assert "disk full" in err_summary["error"]
    assert err_summary["errors"] == ["disk full"]
    assert err_summary["probed"] == 0
    assert err_summary["probed_confirmed"] == 0
    assert err_summary["probed_failed"] == 0
    assert len(err_resp.json()["items"]) == 1


def test_copilot_refresh_persists_snapshot_and_state_exposes_reasoning_efforts(monkeypatch, tmp_path):
    from ouroboros import capability_evidence as ce
    from ouroboros.copilot_model_limits import catalog_item_capabilities, metadata_scope

    copilot_payload = {
        "data": [{
            "id": "claude-opus-5.5",
            "name": "Claude Opus 5.5",
            "supported_endpoints": ["/chat/completions", "/responses"],
            "capabilities": {
                "type": "chat",
                "limits": {
                    "max_context_window_tokens": 1000000,
                    "max_prompt_tokens": 983040,
                    "max_output_tokens": 65536,
                },
                "supports": {
                    "reasoning_effort": ["low", "medium", "high", "max"],
                },
            },
            "billing": {
                "token_prices": {
                    "default": {"max_prompt_tokens": 200000},
                    "long_context": {"max_prompt_tokens": 983040},
                },
            },
        }],
    }
    snapshot_calls = []

    real_record = getattr(ce, "record_copilot_catalog_snapshot", None)

    def _record_or_sim(drive_root, *, base_url, api_key, payload, **_kw):
        snapshot_calls.append({"drive_root": pathlib.Path(drive_root), "base_url": base_url, "payload": payload})
        if callable(real_record):
            return real_record(drive_root, base_url=base_url, api_key=api_key, payload=payload, **_kw)
        # Simulate Fix Builder 1's atomic snapshot persistence into capability_evidence.probes when running isolated.
        scope = metadata_scope(base_url, api_key)
        fp = ce.route_fingerprint(
            provider="openai-compatible", base_url=base_url, model="openai-compatible::claude-opus-5.5",
        )
        caps = catalog_item_capabilities(payload["data"][0])
        ce._store_evidence(drive_root, "probes", f"{fp}:{scope}", {
            "status": ce.STATUS_CONFIRMED,
            "source": ce.SOURCE_PROVIDER_METADATA,
            "metadata_scope": scope,
            "window_tokens": caps["max_input_tokens"],
            "window_kind": "input",
            "declared_limits": [
                {"kind": "total", "tokens": caps["context_window"]},
                {"kind": "input", "tokens": caps["max_input_tokens"]},
            ],
            "pricing_tiers": caps["pricing_tiers"],
            "catalog_details": {
                "reasoning_efforts": caps["reasoning_efforts"],
                "reasoning_off_supported": caps["reasoning_off_supported"],
            },
            "ts": "2099-01-01T00:00:00+00:00",
        })
        return 1

    monkeypatch.setattr(ce, "record_copilot_catalog_snapshot", _record_or_sim, raising=False)
    monkeypatch.setattr("ouroboros.vision_routing.record_catalog_image_input", lambda *_a, **_k: None)

    class CopilotClient:
        async def get(self, url, **_kwargs):
            return _Response(copilot_payload)

    # Preview (record_image_input=False) must NOT persist snapshot.
    asyncio.run(model_catalog_api._fetch_openai_compatible_model_catalog(
        CopilotClient(), "openai-compatible", "GitHub Copilot", "ghu_secret",
        "https://api.githubcopilot.com", record_image_input=False, drive_root=tmp_path,
    ))
    assert snapshot_calls == []

    # Passive GET (persist_copilot_snapshot=False) stays read-only and must NOT write probes/limits.
    asyncio.run(model_catalog_api._fetch_openai_compatible_model_catalog(
        CopilotClient(), "openai-compatible", "GitHub Copilot", "ghu_secret",
        "https://api.githubcopilot.com", record_image_input=True, drive_root=tmp_path,
        persist_copilot_snapshot=False,
    ))
    assert snapshot_calls == []

    # Explicit Refresh (persist_copilot_snapshot=True) persists Copilot snapshot immediately.
    status = {"attempted": False, "saved": True, "stored": 0, "errors": []}
    asyncio.run(model_catalog_api._fetch_openai_compatible_model_catalog(
        CopilotClient(), "openai-compatible", "GitHub Copilot", "ghu_secret",
        "https://api.githubcopilot.com", record_image_input=True, drive_root=tmp_path,
        persist_copilot_snapshot=True, copilot_snapshot_status=status,
    ))
    assert len(snapshot_calls) == 1
    assert status["attempted"] is True and status["saved"] is True and status["stored"] == 1
    assert snapshot_calls[0]["drive_root"] == tmp_path
    assert snapshot_calls[0]["base_url"] == "https://api.githubcopilot.com"

    # Immediately after Refresh, before any chat turn, /api/state capability lookup surfaces reasoning_efforts!
    settings = {
        "OPENAI_COMPATIBLE_BASE_URL": "https://api.githubcopilot.com",
        "OPENAI_COMPATIBLE_API_KEY": "ghu_secret",
    }
    caps = gateway_state._primary_model_capabilities(
        tmp_path,
        {"model": "openai-compatible::claude-opus-5.5", "use_local": False, "credential_profile_id": ""},
        settings,
    )
    assert caps["reasoning_efforts"] == ["low", "medium", "high", "max"]
    assert caps["context_window"] == 1000000
    assert caps["pricing_tiers"] == {"default": 200000, "long_context": 983040}


def test_state_snapshot_memoizes_shared_routes_and_reads_evidence_once(monkeypatch, tmp_path):
    from ouroboros import capability_evidence as ce
    import ouroboros.foundry_model_catalog as fmc

    evidence_reads = []
    sentinel_evidence = {"probes": {}, "owner_acks": {}}
    monkeypatch.setattr(ce, "_read", lambda root: (evidence_reads.append(pathlib.Path(root)), sentinel_evidence)[1])

    route_reads = []

    def _fake_read(drive_root, *, provider, model, base_url="", api_key="", options=None, evidence_data=None):
        route_reads.append((model, evidence_data))
        return {
            "context_window": 400000,
            "reasoning_efforts": ["low", "medium", "high"],
            "capability_source": "foundry_registry+probe",
        }

    monkeypatch.setattr(fmc, "read_cached_route_capabilities", _fake_read)

    # Exercise shared memo + single evidence snapshot across Main + 5 Projects (4 sharing Main's route, 1 distinct, 1 local).
    settings = {"OPENAI_COMPATIBLE_BASE_URL": "https://api.githubcopilot.com", "OPENAI_COMPATIBLE_API_KEY": "k"}
    main_primary = {"model": "openai-compatible::gpt-6.2-sol", "use_local": False, "credential_profile_id": ""}
    projects = [
        {"id": f"p{i}", "cognition": {"primary_model": dict(main_primary)}} for i in range(4)
    ] + [
        {"id": "p4", "cognition": {"primary_model": {"model": "openai-compatible::claude-opus-5.5", "use_local": False, "credential_profile_id": ""}}},
        {"id": "p5", "cognition": {"primary_model": {"model": "openai-compatible::gpt-6.2-sol", "use_local": True, "credential_profile_id": ""}}},
    ]

    # Call the real _state_snapshot with lightweight stubs around unrelated subsystems.
    monkeypatch.setattr("ouroboros.config.load_settings", lambda: {**settings, "OUROBOROS_MODEL": main_primary["model"]})
    monkeypatch.setattr("ouroboros.projects_registry.projects_summary", lambda *_a, **_k: projects)
    monkeypatch.setattr("ouroboros.projects_registry.reserved_project_chat_ids", lambda *_a, **_k: set())
    monkeypatch.setattr("ouroboros.projects_registry.bindings_revision", lambda *_a, **_k: "rev1")
    monkeypatch.setattr("ouroboros.gateway.ui_preferences.main_room_revision", lambda *_a, **_k: 1)
    monkeypatch.setattr(gateway_state, "_boot_document", lambda _req: {})
    monkeypatch.setattr(gateway_state, "_task_bindings_safe", lambda *_a, **_k: {})
    monkeypatch.setattr(gateway_state, "_direct_turns_snapshot_safe", lambda **_k: [])
    monkeypatch.setattr(gateway_state, "_chat_activities_snapshot_safe", lambda *_a, **_k: {})
    monkeypatch.setattr("ouroboros.gateway.main_decisions.main_decisions_snapshot", lambda *_a, **_k: {"current_questions": []})
    monkeypatch.setattr("ouroboros.gateway.work_projection.works_snapshot", lambda *_a, **_k: {})
    monkeypatch.setattr("ouroboros.usage_accounting.usage_writer_snapshot", lambda *_a, **_k: {})
    monkeypatch.setattr("ouroboros.usage_accounting.usage_projection", lambda *_a, **_k: {})
    monkeypatch.setattr("supervisor.queue.get_evolution_status_snapshot", lambda **_k: {})
    monkeypatch.setattr("supervisor.state.load_state", lambda: {})

    fake_request = types.SimpleNamespace(app=types.SimpleNamespace(state=types.SimpleNamespace(drive_root=tmp_path)))
    snap = gateway_state._state_snapshot(fake_request)

    assert len(evidence_reads) == 1
    assert len(route_reads) == 2  # Main + 4 projects collapsed into 1 lookup; p4 = 2nd lookup; p5 (local) = 0 lookups.
    assert all(ev is sentinel_evidence for _m, ev in route_reads)
    assert snap["primary_model_capabilities"]["reasoning_efforts"] == ["low", "medium", "high"]
    assert all(p["cognition"]["primary_model_capabilities"]["context_window"] == 400000 for p in snap["projects"][:5])
    assert "primary_model_capabilities" not in snap["projects"][5]["cognition"]


def test_primary_model_capabilities_pure_disk_helper(monkeypatch, tmp_path):
    seen = []
    fake_fmc = types.ModuleType("ouroboros.foundry_model_catalog")

    def _read(drive_root, *, provider, model, base_url="", api_key="", options=None):
        seen.append((provider, model, base_url))
        if "gpt-6.2-sol" in model:
            return {
                "context_window": 400000,
                "max_output_tokens": 128000,
                "reasoning_efforts": ["low", "medium", "high"],
                "reasoning_off_supported": False,
                "capability_source": "foundry_registry+probe",
            }
        return {}

    fake_fmc.read_cached_route_capabilities = _read
    monkeypatch.setitem(sys.modules, "ouroboros.foundry_model_catalog", fake_fmc)

    settings = {"OPENAI_COMPATIBLE_BASE_URL": "https://api.githubcopilot.com", "OPENAI_COMPATIBLE_API_KEY": "k"}
    caps = gateway_state._primary_model_capabilities(
        tmp_path, {"model": "openai-compatible::gpt-6.2-sol", "use_local": False, "credential_profile_id": ""}, settings,
    )
    assert caps["reasoning_efforts"] == ["low", "medium", "high"]
    assert caps["context_window"] == 400000
    assert seen and seen[0][1] == "openai-compatible::gpt-6.2-sol"

    # Local model and unknown model return empty dict cleanly without raising.
    assert gateway_state._primary_model_capabilities(
        tmp_path, {"model": "openai-compatible::gpt-6.2-sol", "use_local": True, "credential_profile_id": ""}, settings,
    ) == {}
    assert gateway_state._primary_model_capabilities(
        tmp_path, {"model": "openai::unknown-model", "use_local": False, "credential_profile_id": ""}, settings,
    ) == {}


def test_model_catalog_capability_contracts_and_js_mirrors_match():
    assert "GET /api/model-catalog" in HTTP_ENDPOINTS
    assert "GET /api/model-catalog" in HTTP_SHAPES
    assert "POST /api/model-catalog/refresh" in HTTP_ENDPOINTS
    assert "POST /api/model-catalog/refresh" in HTTP_SHAPES
    assert "403" in HTTP_SHAPES["POST /api/model-catalog/refresh"].responses
    doc = contract_document()
    assert "ModelCatalogRefreshRequest" in doc["schemas"]
    assert "ModelCatalogRefreshResponse" in doc["schemas"]

    modules = pathlib.Path(__file__).resolve().parents[1] / "web" / "modules"
    mgmt_js = (modules / "management_contract_types.js").read_text(encoding="utf-8")
    client_js = (modules / "client_contract_types.js").read_text(encoding="utf-8")

    for cls in (
        management_contracts.ModelCatalogItem,
        management_contracts.ModelCatalogRefreshRequest,
        management_contracts.ModelCatalogRefreshResponse,
    ):
        assert _js_typedef_fields(mgmt_js, cls.__name__) == set(get_type_hints(cls, include_extras=True)), cls.__name__

    assert _js_typedef_fields(client_js, "PrimaryModelCapabilities") == set(
        get_type_hints(management_contracts.PrimaryModelCapabilities, include_extras=True)
    )


def test_api_model_catalog_refresh_coalesces_concurrent_and_rejoined_calls(monkeypatch, tmp_path):
    import threading
    from starlette.requests import Request

    import ouroboros.foundry_model_catalog as fmc

    started = threading.Event()
    release = threading.Event()
    call_count = 0

    def _slow_refresh(drive_root, *, settings, connection="", model="", probe_thinking=True, force_probe=False):
        nonlocal call_count
        call_count += 1
        started.set()
        assert release.wait(timeout=5.0)
        return {
            "ok": True, "saved": True, "origins": [], "discovered": 1, "pruned": [],
            "probed": 1, "probed_attempted": 1, "probed_confirmed": 1, "probed_failed": 0, "errors": [],
        }

    monkeypatch.setattr(fmc, "refresh_foundry_catalog", _slow_refresh)
    monkeypatch.setattr(model_catalog_api, "load_settings", lambda: {})
    monkeypatch.setattr(model_catalog_api, "_subscription_model_catalog",
                        lambda _s, _p: {"items": [], "errors": [], "model_sources": []})
    monkeypatch.setattr(model_catalog_api, "_provider_specs", lambda *_a, **_k: [])

    def _make_request(payload_bytes: bytes) -> Request:
        sent = False

        async def _receive():
            nonlocal sent
            if sent:
                return {"type": "http.request", "body": b"", "more_body": False}
            sent = True
            return {"type": "http.request", "body": payload_bytes, "more_body": False}

        app = types.SimpleNamespace(state=types.SimpleNamespace(drive_root=tmp_path))
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/model-catalog/refresh",
            "headers": [(b"content-type", b"application/json")],
            "app": app,
        }
        return Request(scope, _receive)

    async def _run():
        # First client starts refresh, then disconnects/cancels mid-flight (simulating client timeout).
        req1 = asyncio.create_task(model_catalog_api.api_model_catalog_refresh(_make_request(b'{"probe_thinking": true}')))
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()

        req1.cancel()
        try:
            await req1
        except asyncio.CancelledError:
            pass

        # Second and third callers arrive while the shielded refresh is still running: both rejoin it.
        req2 = asyncio.create_task(model_catalog_api.api_model_catalog_refresh(_make_request(b'{"probe_thinking": true}')))
        req3 = asyncio.create_task(model_catalog_api.api_model_catalog_refresh(_make_request(b'{"probe_thinking": true}')))
        await asyncio.sleep(0.02)
        assert call_count == 1

        release.set()
        resp2, resp3 = await asyncio.gather(req2, req3)
        assert resp2.status_code == 200
        assert resp3.status_code == 200
        assert json.loads(resp2.body)["refresh_summary"]["probed_confirmed"] == 1
        assert json.loads(resp3.body)["refresh_summary"]["probed_confirmed"] == 1
        assert call_count == 1

        # Once settled, a subsequent refresh runs fresh.
        resp4 = await model_catalog_api.api_model_catalog_refresh(_make_request(b'{"probe_thinking": true}'))
        assert resp4.status_code == 200
        assert call_count == 2

    asyncio.run(_run())

