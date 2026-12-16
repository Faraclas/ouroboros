"""Offline hermetic tests for Azure Foundry model catalog, thinking probes, and Copilot capabilities."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from ouroboros import capability_evidence as ce
from ouroboros import copilot_model_limits as cm
from ouroboros import foundry_model_catalog as fmc
from ouroboros import llm_probe
from ouroboros import response_limits as rl
from ouroboros.context_view_facts import window_projection
from ouroboros.context_window import resolve_window
from ouroboros.provider_models import ANTHROPIC_BASE_URL

FOUNDRY_ORIGIN = "https://viper-test.services.ai.azure.com"
FOUNDRY_OPENAI_BASE = f"{FOUNDRY_ORIGIN}/openai/v1"
FOUNDRY_ANTHROPIC_BASE = f"{FOUNDRY_ORIGIN}/anthropic/v1"


class _FakeResp:
    def __init__(self, status_code: int = 200, body=None, headers: dict | None = None, url: str = "https://example.test"):
        self.status_code = status_code
        self._body = {} if body is None else body
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self._url = url

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            req = httpx.Request("GET", self._url)
            resp = httpx.Response(self.status_code, request=req, json=self._body if isinstance(self._body, (dict, list)) else {"error": str(self._body)})
            raise httpx.HTTPStatusError(f"HTTP {self.status_code}: {self._body}", request=req, response=resp)


class _FakeClient:
    def __init__(self, handler):
        self._handler = handler
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self._handler(url, kwargs)

    def close(self):
        pass


def _foundry_settings() -> dict:
    return {
        "OUROBOROS_CONNECTIONS": [
            {
                "kind": "openai-compatible",
                "name": "azure-openai",
                "enabled": True,
                "base_url": FOUNDRY_OPENAI_BASE,
                "api_key": "az-key-123",
            },
            {
                "kind": "anthropic",
                "name": "azure-anthropic",
                "enabled": True,
                "base_url": FOUNDRY_ANTHROPIC_BASE,
                "api_key": "az-key-123",
            },
        ],
    }


# --- 1. Deployment discovery (GA v1 + preview fallback + auth preservation) ---


def test_fetch_foundry_deployments_ga_v1_normalizes_region_and_items():
    def handler(url, kwargs):
        assert url == f"{FOUNDRY_ORIGIN}/api/projects/_default/deployments?api-version=v1"
        assert kwargs["headers"] == {"api-key": "secret-k"}
        return _FakeResp(
            200,
            body={
                "value": [
                    {
                        "name": "gpt-5.4-prod",
                        "modelName": "gpt-5.4",
                        "modelVersion": "2026-03-01",
                        "modelPublisher": "OpenAI",
                        "sku": {"name": "GlobalStandard", "capacity": 50},
                    },
                    {
                        "name": "claude-opus-4-6",
                        "modelName": "claude-opus-4-6",
                        "modelVersion": "1",
                        "modelPublisher": "Anthropic",
                    },
                    {"name": "failed-dep", "modelName": "gpt-5.4", "status": "failed"},
                ]
            },
            headers={"x-ms-region": "Central US"},
            url=url,
        )

    deps, region = fmc.fetch_foundry_deployments(FOUNDRY_ORIGIN, "secret-k", client=_FakeClient(handler))
    assert region == "centralus"
    assert [d["id"] for d in deps] == ["gpt-5.4-prod", "claude-opus-4-6"]
    assert deps[0]["model_name"] == "gpt-5.4"
    assert deps[0]["model_version"] == "2026-03-01"
    assert deps[0]["publisher"] == "OpenAI"
    assert deps[0]["api_source"] == "foundry_v1"
    assert deps[1]["publisher"] == "Anthropic"


@pytest.mark.parametrize("v1_status", [404, 405, 501])
def test_fetch_foundry_deployments_falls_back_to_preview_api(v1_status):
    seen = []

    def handler(url, kwargs):
        seen.append(url)
        if "api-version=v1" in url:
            return _FakeResp(v1_status, body={"error": "not supported"}, url=url)
        return _FakeResp(
            200,
            body={
                "data": [
                    {"id": "gpt-5.3", "model": "gpt-5.3", "status": "succeeded"},
                    {"id": "pending-one", "model": "gpt-5.3", "status": "creating"},
                ]
            },
            headers={"x-ms-region": "East US 2"},
            url=url,
        )

    deps, region = fmc.fetch_foundry_deployments(FOUNDRY_ORIGIN, "k", client=_FakeClient(handler))
    assert len(seen) == 2
    assert "api-version=2023-03-15-preview" in seen[1]
    assert region == "eastus2"
    assert len(deps) == 1 and deps[0]["id"] == "gpt-5.3"
    assert deps[0]["publisher"] == "OpenAI"
    assert deps[0]["api_source"] == "azure_preview_2023_03_15"


@pytest.mark.parametrize("auth_status", [401, 403])
def test_fetch_foundry_deployments_never_swallows_auth_errors(auth_status):
    client = _FakeClient(lambda url, _kw: _FakeResp(auth_status, body={"error": "denied"}, url=url))
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        fmc.fetch_foundry_deployments(FOUNDRY_ORIGIN, "bad-key", client=client)
    assert exc_info.value.response.status_code == auth_status
    assert len(client.calls) == 1  # no fallback on auth error


# --- 2. Microsoft Foundry Model Registry lookup -------------------------------


def test_fetch_foundry_registry_limits_parses_openai_dict_and_anthropic_list():
    def openai_handler(url, kwargs):
        assert url == "https://ai.azure.com/api/centralus/modelregistry/v1.0/registry/models"
        assert kwargs["params"]["assetIdOrReference"] == "azureml://registries/azure-openai/models/gpt-5.4/versions/2026-03-01"
        return _FakeResp(200, body={
            "properties": {
                "textContextWindow": "1050000",
                "maxInputTokens": "1050000",
                "maxOutputTokens": "128000",
                "inferenceTasks": '["chat-completion", "responses"]',
            }
        })

    oa = fmc.fetch_foundry_registry_limits("Central US", "OpenAI", "gpt-5.4", "2026-03-01", client=_FakeClient(openai_handler))
    assert oa == {
        "registry": "azure-openai",
        "region": "centralus",
        "model_name": "gpt-5.4",
        "model_version": "2026-03-01",
        "context_window": 1_050_000,
        "max_input_tokens": 1_050_000,
        "max_output_tokens": 128_000,
        "inference_tasks": ["chat-completion", "responses"],
        "source": "azure_foundry_registry",
    }

    def anthropic_handler(url, kwargs):
        assert kwargs["params"]["assetIdOrReference"] == "azureml://registries/azureml-anthropic/models/claude-opus-4-6/versions/1"
        return _FakeResp(200, body=[{
            "modelMetadata": {
                "contextWindow": 1_000_000,
                "maxOutputTokens": 64_000,
                "inferenceTasks": ["messages"],
            }
        }])

    an = fmc.fetch_foundry_registry_limits("centralus", "Anthropic", "claude-opus-4-6", "1", client=_FakeClient(anthropic_handler))
    assert an["registry"] == "azureml-anthropic"
    assert an["context_window"] == 1_000_000
    assert an["max_output_tokens"] == 64_000
    assert an["inference_tasks"] == ["messages"]


def test_fetch_foundry_registry_limits_degrades_cleanly_on_error():
    assert fmc.fetch_foundry_registry_limits("centralus", "OpenAI", "gpt-5.4", "1", client=_FakeClient(lambda u, k: _FakeResp(404))) is None

    def boom(_u, _k):
        raise httpx.ConnectError("offline")

    assert fmc.fetch_foundry_registry_limits("centralus", "Anthropic", "claude-opus-4-6", "1", client=_FakeClient(boom)) is None


# --- 3. Strict on-demand, zero-TTL, lazy single-model & single-flight ---------


def test_cached_foundry_catalog_has_zero_ttl_and_zero_network_io(tmp_path, monkeypatch):
    old_ts = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
    with ce._store_transaction(tmp_path):
        data = ce._load(tmp_path)
        data["foundry_catalog"][FOUNDRY_ORIGIN] = {
            "origin": FOUNDRY_ORIGIN,
            "region": "centralus",
            "refreshed_at": old_ts,
            "deployments": {
                "claude-opus-4-6": {
                    "id": "claude-opus-4-6",
                    "model_name": "claude-opus-4-6",
                    "model_version": "1",
                    "publisher": "Anthropic",
                    "region": "centralus",
                    "registry": "azureml-anthropic",
                    "context_window": 1_000_000,
                    "max_input_tokens": 1_000_000,
                    "max_output_tokens": 64_000,
                    "inference_tasks": ["messages"],
                    "limits_source": "azure_foundry_registry",
                    "limits_observed_at": old_ts,
                    "reasoning_efforts": ["none", "low", "medium", "high", "max"],
                    "reasoning_off_supported": True,
                    "thinking_probe": {"status": "ok", "reasoning_efforts": ["none", "low", "medium", "high", "max"], "reasoning_off_supported": True, "probed_at": old_ts},
                },
                "gpt-5.4": {
                    "id": "gpt-5.4",
                    "model_name": "gpt-5.4",
                    "model_version": "2026-03-01",
                    "publisher": "OpenAI",
                    "region": "centralus",
                    "registry": "azure-openai",
                    "context_window": 1_050_000,
                    "max_input_tokens": 1_050_000,
                    "max_output_tokens": 128_000,
                    "inference_tasks": ["chat-completion", "responses"],
                    "limits_source": "azure_foundry_registry",
                    "limits_observed_at": old_ts,
                    "reasoning_efforts": ["none", "low", "medium", "high", "xhigh"],
                    "reasoning_off_supported": True,
                    "thinking_probe": {"status": "ok", "reasoning_efforts": ["none", "low", "medium", "high", "xhigh"], "reasoning_off_supported": True, "probed_at": old_ts},
                },
            },
        }
        ce._save(tmp_path, data)

    def no_network(*_args, **_kwargs):
        raise AssertionError("Confirmed foundry catalog entries must perform zero network I/O")

    monkeypatch.setattr(fmc, "fetch_foundry_deployments", no_network)
    monkeypatch.setattr(fmc, "fetch_foundry_registry_limits", no_network)
    monkeypatch.setattr(llm_probe, "probe_thinking_capabilities", no_network)

    # Pure disk route capabilities for both Anthropic and OpenAI families
    an_caps = fmc.read_cached_route_capabilities(
        tmp_path, provider="anthropic", model="anthropic@azure-anthropic::claude-opus-4-6", base_url=FOUNDRY_ANTHROPIC_BASE,
    )
    assert an_caps["context_window"] == 1_000_000
    assert an_caps["max_output_tokens"] == 64_000
    assert an_caps["reasoning_efforts"] == ["none", "low", "medium", "high", "max"]
    assert an_caps["reasoning_off_supported"] is True

    oa_caps = fmc.read_cached_route_capabilities(
        tmp_path, provider="openai-compatible", model="openai-compatible@azure-openai::gpt-5.4", base_url=FOUNDRY_OPENAI_BASE,
    )
    assert oa_caps["context_window"] == 1_050_000
    assert oa_caps["max_output_tokens"] == 128_000
    assert oa_caps["reasoning_efforts"] == ["none", "low", "medium", "high", "xhigh"]

    # ensure_foundry_origin_cataloged & ensure_foundry_model_cataloged make ZERO network calls
    assert fmc.ensure_foundry_origin_cataloged(tmp_path, origin=FOUNDRY_ORIGIN, api_key="k") is not None
    assert fmc.ensure_foundry_model_cataloged(
        tmp_path, model="anthropic@azure-anthropic::claude-opus-4-6",
        base_url=FOUNDRY_ANTHROPIC_BASE, api_key="k", provider="anthropic", probe_thinking=True,
    ) is not None

    # capability_evidence.probe & response_limits serve confirmed, non-stale evidence even 120 days later
    ev_an = ce.probe(tmp_path, provider="anthropic", model="anthropic@azure-anthropic::claude-opus-4-6", base_url=FOUNDRY_ANTHROPIC_BASE, allow_fetch=False)
    assert ev_an.status == ce.STATUS_CONFIRMED and ev_an.stale is False
    assert ev_an.window_tokens == 1_000_000
    assert ev_an.response_limit["max_output_tokens"] == 64_000
    assert ev_an.response_limit["status"] == "confirmed"
    assert ev_an.response_limit["stale"] is False

    rec = resolve_window(ev_an, 64_000, root=tmp_path, bound=False)
    proj = window_projection(rec)
    assert "Azure Foundry Model Registry (claude-opus-4-6 1)" in proj["text"]
    assert "Copilot catalog API" not in proj["text"]

    ev_oa = ce.probe(tmp_path, provider="openai-compatible", model="openai-compatible@azure-openai::gpt-5.4", base_url=FOUNDRY_OPENAI_BASE, allow_fetch=False)
    assert ev_oa.status == ce.STATUS_CONFIRMED and ev_oa.window_tokens == 1_050_000
    assert ev_oa.response_limit["max_output_tokens"] == 128_000


def test_ensure_foundry_model_cataloged_single_flight_and_single_model_lookup(tmp_path, monkeypatch):
    dep_calls = 0
    reg_calls = []
    barrier = threading.Barrier(3)

    def fake_deps(origin, api_key, **_kw):
        nonlocal dep_calls
        dep_calls += 1
        time.sleep(0.03)
        return ([
            {"id": "gpt-5.4", "model_name": "gpt-5.4", "model_version": "2026-03-01", "publisher": "OpenAI", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
            {"id": "other-model", "model_name": "gpt-5.3", "model_version": "1", "publisher": "OpenAI", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
        ], "centralus")

    def fake_reg(region, publisher, model_name, model_version, **_kw):
        reg_calls.append(model_name)
        return {
            "registry": "azure-openai", "region": region, "model_name": model_name, "model_version": model_version,
            "context_window": 1_050_000, "max_input_tokens": 1_050_000, "max_output_tokens": 128_000,
            "inference_tasks": ["responses"], "source": "azure_foundry_registry",
        }

    monkeypatch.setattr(fmc, "fetch_foundry_deployments", fake_deps)
    monkeypatch.setattr(fmc, "fetch_foundry_registry_limits", fake_reg)

    results = []

    def worker():
        barrier.wait()
        res = fmc.ensure_foundry_model_cataloged(
            tmp_path, model="openai-compatible@azure-openai::gpt-5.4",
            base_url=FOUNDRY_OPENAI_BASE, api_key="k", provider="openai-compatible",
        )
        results.append(res)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert dep_calls == 1
    assert reg_calls == ["gpt-5.4"]  # ONLY the requested model was queried in Registry
    assert all(r and r["context_window"] == 1_050_000 for r in results)
    assert fmc.read_cached_foundry_deployment(tmp_path, FOUNDRY_ORIGIN, "other-model") is None


# --- 4. Explicit refresh_foundry_catalog (prune, preserve, cooldown) ----------


def test_refresh_foundry_catalog_prunes_preserves_probes_and_limits(tmp_path, monkeypatch):
    settings = _foundry_settings()
    phase = {"step": 1}
    probe_calls = []

    def fake_deps(origin, api_key, **_kw):
        if phase["step"] == 1:
            return ([
                {"id": "gpt-5.4", "model_name": "gpt-5.4", "model_version": "1", "publisher": "OpenAI", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
                {"id": "claude-opus-4-6", "model_name": "claude-opus-4-6", "model_version": "1", "publisher": "Anthropic", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
                {"id": "old-removed", "model_name": "gpt-5.3", "model_version": "1", "publisher": "OpenAI", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
                {"id": "Microsoft-Decision-1.1", "model_name": "Microsoft-Decision-1.1", "model_version": "1", "publisher": "Microsoft", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
            ], "centralus")
        return ([
            {"id": "gpt-5.4", "model_name": "gpt-5.4", "model_version": "1", "publisher": "OpenAI", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
            {"id": "claude-opus-4-6", "model_name": "claude-opus-4-6", "model_version": "2", "publisher": "Anthropic", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
        ], "centralus")

    def fake_reg(region, publisher, model_name, model_version, **_kw):
        if phase["step"] == 2 and model_name == "gpt-5.4":
            return None  # simulate Registry failure — prior limits MUST survive!
        return {
            "registry": "azure-openai" if publisher == "OpenAI" else "azureml-anthropic",
            "region": region, "model_name": model_name, "model_version": model_version,
            "context_window": 1_050_000 if publisher == "OpenAI" else 1_000_000,
            "max_input_tokens": 1_000_000,
            "max_output_tokens": 128_000 if publisher == "OpenAI" else 64_000,
            "inference_tasks": ["responses"] if publisher == "OpenAI" else ["messages"],
            "source": "azure_foundry_registry",
        }

    def fake_probe(model, *, settings, inference_tasks=(), timeout=20.0):
        probe_calls.append(model)
        efforts = ["none", "low", "medium", "high", "xhigh"] if "gpt" in model else ["none", "low", "medium", "high", "max"]
        return {
            "status": "ok", "wire": "test", "reasoning_efforts": efforts,
            "reasoning_off_supported": True, "results": {}, "probed_at": ce.utc_now_iso(), "error": "",
        }

    monkeypatch.setattr(fmc, "fetch_foundry_deployments", fake_deps)
    monkeypatch.setattr(fmc, "fetch_foundry_registry_limits", fake_reg)
    monkeypatch.setattr(fmc, "_run_thinking_probe", fake_probe)

    res1 = fmc.refresh_foundry_catalog(tmp_path, settings=settings, probe_thinking=True)
    assert res1["ok"] is True
    assert res1["discovered"] == 4
    assert res1["probed"] == 3  # Microsoft-Decision-1.1 skipped!
    assert "Microsoft-Decision-1.1" not in " ".join(probe_calls)

    # Step 2: old-removed pruned, gpt-5.4 unchanged (probe preserved AND limits preserved despite Registry None),
    # claude-opus-4-6 version bumped 1 -> 2 (re-probed!)
    phase["step"] = 2
    probe_calls.clear()
    res2 = fmc.refresh_foundry_catalog(tmp_path, settings=settings, probe_thinking=True)
    assert res2["ok"] is True
    assert "old-removed" in res2["pruned"]
    assert fmc.read_cached_foundry_deployment(tmp_path, FOUNDRY_ORIGIN, "old-removed") is None
    assert probe_calls == ["anthropic@azure-anthropic::claude-opus-4-6"]
    gpt_saved = fmc.read_cached_foundry_deployment(tmp_path, FOUNDRY_ORIGIN, "gpt-5.4")
    assert gpt_saved["context_window"] == 1_050_000
    assert gpt_saved["reasoning_efforts"] == ["none", "low", "medium", "high", "xhigh"]

    # Step 3: force_probe=True re-probes unchanged gpt-5.4 too
    probe_calls.clear()
    res3 = fmc.refresh_foundry_catalog(tmp_path, settings=settings, probe_thinking=True, force_probe=True)
    assert res3["probed"] == 2
    assert set(probe_calls) == {
        "openai-compatible@azure-openai::gpt-5.4",
        "anthropic@azure-anthropic::claude-opus-4-6",
    }


def test_refresh_foundry_catalog_respects_transient_probe_cooldown(tmp_path, monkeypatch):
    settings = _foundry_settings()
    probe_calls = []

    monkeypatch.setattr(fmc, "fetch_foundry_deployments", lambda o, k, **_kw: ([
        {"id": "gpt-5.4", "model_name": "gpt-5.4", "model_version": "1", "publisher": "OpenAI", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
    ], "centralus"))
    monkeypatch.setattr(fmc, "fetch_foundry_registry_limits", lambda *a, **kw: {
        "registry": "azure-openai", "region": "centralus", "model_name": "gpt-5.4", "model_version": "1",
        "context_window": 1_050_000, "max_input_tokens": 1_050_000, "max_output_tokens": 128_000,
        "inference_tasks": ["responses"], "source": "azure_foundry_registry",
    })

    def fake_probe(model, **_kw):
        probe_calls.append(model)
        return {
            "status": "transient_error", "wire": "openai_responses", "reasoning_efforts": [],
            "reasoning_off_supported": False, "results": {}, "probed_at": ce.utc_now_iso(), "error": "HTTP 429",
        }

    monkeypatch.setattr(fmc, "_run_thinking_probe", fake_probe)

    res1 = fmc.refresh_foundry_catalog(tmp_path, settings=settings, probe_thinking=True)
    assert res1["ok"] is False and len(probe_calls) == 1
    saved = fmc.read_cached_foundry_deployment(tmp_path, FOUNDRY_ORIGIN, "gpt-5.4")
    assert saved["thinking_probe"]["status"] == "transient_error"
    assert "reasoning_efforts" not in saved  # never claimed unsupported!

    # Second refresh within 30-min cooldown skips probing!
    res2 = fmc.refresh_foundry_catalog(tmp_path, settings=settings, probe_thinking=True)
    assert len(probe_calls) == 1
    assert res2["origins"][0]["preserved_probes"] == 0
    assert res2["origins"][0]["probes_cooling_down"] == 1
    assert res2["ok"] is False


# --- 5. Native empirical thinking probe (Anthropic + OpenAI /responses & /chat)


def _stub_accounted_one_shot(monkeypatch, recorded_sources: list[str]):
    def fake_one_shot(target, candidate, send, *, source):
        recorded_sources.append(source)
        return send(candidate)

    monkeypatch.setattr(llm_probe, "accounted_one_shot", fake_one_shot)


def test_probe_thinking_anthropic_adaptive_and_rejects_thinking_block_on_none(monkeypatch):
    sources = []
    _stub_accounted_one_shot(monkeypatch, sources)
    settings = _foundry_settings()

    def fake_post(url, *, headers, json, timeout, **kwargs):
        assert url == f"{FOUNDRY_ANTHROPIC_BASE}/messages"
        assert json["max_tokens"] == llm_probe.THINKING_PROBE_MAX_TOKENS
        assert json["messages"] == [{"role": "user", "content": llm_probe.THINKING_PROBE_PROMPT}]
        if json.get("thinking", {}).get("type") == "disabled":
            # Simulate a model that STILL returns a thinking block even when disabled
            return _FakeResp(200, body={"content": [{"type": "thinking", "thinking": "2+2=4"}, {"type": "text", "text": "4"}]}, url=url)
        effort = json.get("output_config", {}).get("effort")
        if effort == "xhigh":
            return _FakeResp(400, body={"error": {"message": "unsupported effort xhigh"}}, url=url)
        return _FakeResp(200, body={"content": [{"type": "text", "text": "4"}]}, url=url)

    monkeypatch.setattr(httpx, "post", fake_post)
    res = fmc._run_thinking_probe("anthropic@azure-anthropic::claude-opus-4-6", settings=settings)
    assert res["status"] == "ok"
    assert res["wire"] == "anthropic_messages"
    assert res["reasoning_efforts"] == ["low", "medium", "high", "max"]
    assert res["reasoning_off_supported"] is False
    assert res["results"]["none"]["supported"] is False
    assert all(s == "thinking_probe" for s in sources)


def test_probe_thinking_openai_responses_checks_none_reasoning_tokens(monkeypatch):
    sources = []
    _stub_accounted_one_shot(monkeypatch, sources)
    settings = _foundry_settings()

    def fake_post(url, *, headers, json, timeout, **kwargs):
        assert url == f"{FOUNDRY_OPENAI_BASE}/responses"
        assert json["max_output_tokens"] == 128
        effort = json["reasoning"]["effort"]
        if effort in {"minimal", "max"}:
            return _FakeResp(400, body={"error": {"message": f"unsupported effort {effort}"}}, url=url)
        if effort == "none":
            return _FakeResp(200, body={
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "4"}]}],
                "usage": {"output_tokens_details": {"reasoning_tokens": 0}},
            }, url=url)
        return _FakeResp(200, body={
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "4"}]}],
        }, url=url)

    monkeypatch.setattr(httpx, "post", fake_post)
    res = fmc._run_thinking_probe(
        "openai-compatible@azure-openai::gpt-5.4",
        settings=settings,
        inference_tasks=["responses"],
    )
    assert res["status"] == "ok"
    assert res["wire"] == "openai_responses"
    assert res["reasoning_efforts"] == ["none", "low", "medium", "high", "xhigh"]
    assert res["reasoning_off_supported"] is True

    # Now simulate reasoning_tokens > 0 when effort == "none" -> "none" must be rejected
    def fake_post_still_thinks(url, *, headers, json, timeout, **kwargs):
        if json["reasoning"]["effort"] == "none":
            return _FakeResp(200, body={
                "status": "completed",
                "output": [{"type": "reasoning"}, {"type": "message"}],
                "usage": {"output_tokens_details": {"reasoning_tokens": 12}},
            }, url=url)
        return _FakeResp(200, body={"status": "completed", "output": [{"type": "message"}]}, url=url)

    monkeypatch.setattr(httpx, "post", fake_post_still_thinks)
    res2 = fmc._run_thinking_probe(
        "openai-compatible@azure-openai::gpt-5.4", settings=settings, inference_tasks=["responses"],
    )
    assert res2["status"] == "ok"
    assert "none" not in res2["reasoning_efforts"]
    assert res2["reasoning_off_supported"] is False


def test_probe_thinking_openai_chat_swaps_max_tokens_and_transient_error(monkeypatch):
    sources = []
    _stub_accounted_one_shot(monkeypatch, sources)
    settings = _foundry_settings()

    def fake_post_chat(url, *, headers, json, timeout, **kwargs):
        assert url == f"{FOUNDRY_OPENAI_BASE}/chat/completions"
        if "max_completion_tokens" in json:
            return _FakeResp(400, body={"error": "max_completion_tokens is not supported, use max_tokens"}, url=url)
        effort = json["reasoning_effort"]
        if effort in {"none", "minimal", "xhigh", "max"}:
            return _FakeResp(422, body={"error": "unsupported reasoning_effort"}, url=url)
        return _FakeResp(200, body={"choices": [{"message": {"role": "assistant", "content": "4"}}]}, url=url)

    monkeypatch.setattr(httpx, "post", fake_post_chat)
    res = fmc._run_thinking_probe(
        "openai-compatible@azure-openai::gpt-4o-mini",
        settings=settings,
        inference_tasks=["chat-completion"],
    )
    assert res["status"] == "ok"
    assert res["wire"] == "openai_chat_completions"
    assert res["reasoning_efforts"] == ["low", "medium", "high"]
    assert res["reasoning_off_supported"] is False

    # 429 transient error must NEVER claim unsupported
    def fake_post_429(url, *, headers, json, timeout, **kwargs):
        if json.get("reasoning_effort") == "high":
            return _FakeResp(429, body={"error": "rate limited"}, url=url)
        return _FakeResp(200, body={"choices": [{"message": {"role": "assistant", "content": "4"}}]}, url=url)

    monkeypatch.setattr(httpx, "post", fake_post_429)
    res_429 = fmc._run_thinking_probe(
        "openai-compatible@azure-openai::gpt-4o-mini", settings=settings,
    )
    assert res_429["status"] == "transient_error"
    assert res_429["results"]["high"]["supported"] is None
    assert res_429["results"]["high"]["status"] == "transient_error"


# --- 6. Copilot 2026-08-01 capabilities & cached route capabilities -----------


def test_copilot_catalog_item_capabilities_and_storage(tmp_path, monkeypatch):
    copilot_base = "https://api.business.githubcopilot.com"
    row = {
        "id": "gpt-6.2-sol",
        "capabilities": {
            "tokenizer": "o200k",
            "limits": {
                "max_context_window_tokens": 1_050_000,
                "max_prompt_tokens": 922_000,
                "max_output_tokens": 128_000,
                "max_non_streaming_output_tokens": 32_000,
            },
            "supports": {
                "reasoning_effort": ["xhigh", "low", "high", "medium", "unknown_tier"],
            },
        },
        "billing": {
            "token_prices": {
                "default": {"max_prompt_tokens": 272_000},
                "long_context": {"max_prompt_tokens": 922_000},
            }
        },
    }

    caps = cm.catalog_item_capabilities(row)
    assert caps == {
        "context_window": 1_050_000,
        "max_input_tokens": 922_000,
        "max_output_tokens": 128_000,
        "max_non_streaming_output_tokens": 32_000,
        "pricing_tiers": {"default": 272_000, "long_context": 922_000},
        "reasoning_efforts": ["low", "medium", "high", "xhigh"],
        "reasoning_off_supported": False,
    }

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: _FakeResp(200, body={"data": [row]}))
    ev = ce.probe(
        tmp_path, provider="openai-compatible", model="openai-compatible::gpt-6.2-sol",
        base_url=copilot_base, api_key="cop-key", allow_fetch=True,
    )
    assert ev.catalog_details["reasoning_efforts"] == ["low", "medium", "high", "xhigh"]
    assert ev.catalog_details["reasoning_off_supported"] is False

    # Pure disk read via read_cached_route_capabilities (fail if httpx.get called)
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("no network")))
    cached_caps = fmc.read_cached_route_capabilities(
        tmp_path, provider="openai-compatible", model="openai-compatible::gpt-6.2-sol",
        base_url=copilot_base, api_key="cop-key",
    )
    assert cached_caps["context_window"] == 1_050_000
    assert cached_caps["max_input_tokens"] == 922_000
    assert cached_caps["max_output_tokens"] == 128_000
    assert cached_caps["pricing_tiers"] == {"default": 272_000, "long_context": 922_000}
    assert cached_caps["reasoning_efforts"] == ["low", "medium", "high", "xhigh"]
    assert cached_caps["reasoning_off_supported"] is False
    assert cached_caps["capability_source"] == "copilot_catalog"


# --- 7. Custom-base Anthropic fingerprint preservation ------------------------


def test_response_fingerprint_preserves_custom_anthropic_base_url():
    default_empty = rl._response_fingerprint(provider="anthropic", model="anthropic::claude-opus-4-6", base_url="")
    default_url = rl._response_fingerprint(provider="anthropic", model="anthropic::claude-opus-4-6", base_url=ANTHROPIC_BASE_URL)
    foundry_a = rl._response_fingerprint(provider="anthropic", model="anthropic@azure-anthropic::claude-opus-4-6", base_url=FOUNDRY_ANTHROPIC_BASE)
    foundry_b = rl._response_fingerprint(provider="anthropic", model="anthropic@azure-anthropic::claude-opus-4-6", base_url="https://other.services.ai.azure.com/anthropic/v1")

    assert default_empty == default_url
    assert foundry_a != default_empty
    assert foundry_a != foundry_b


# --- 8. CLI script smoke test -------------------------------------------------


def test_update_model_catalog_cli_wrapper(tmp_path, monkeypatch, capsys):
    import scripts.update_model_catalog as cli

    monkeypatch.setattr("ouroboros.config.load_settings", lambda migrate=False: _foundry_settings())
    monkeypatch.setattr(
        "ouroboros.foundry_model_catalog.refresh_foundry_catalog",
        lambda drive_root, **kwargs: {
            "ok": True,
            "refreshed_at": "2026-12-15T14:00:00+00:00",
            "origins": [{"origin": FOUNDRY_ORIGIN, "region": "centralus", "discovered": 1, "pruned": [], "probed": 0, "preserved_probes": 0, "errors": [], "deployments": {}}],
            "discovered": 1,
            "pruned": [],
            "probed": 0,
            "errors": [],
            "seen_kwargs": {k: v for k, v in kwargs.items() if k != "settings"},
        },
    )

    rc = cli.main(["--json", "--no-probe", "--connection", "azure-openai", "--drive-root", str(tmp_path)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["seen_kwargs"]["probe_thinking"] is False
    assert payload["seen_kwargs"]["connection"] == "azure-openai"


def test_foundry_registry_system_metadata_and_dual_modality_luna():
    """Live ai.azure.com shape: systemMetadata + kvTags + dual-modality gpt-6-luna + decision-1-1 exclusion."""
    from ouroboros.gateway import models as gw_models

    class _Resp:
        status_code = 200
        def json(self):
            return {
                "properties": {"AzureOpenAI-ModelName": "gpt-6.2-astra"},
                "kvTags": {"textContextWindow": "1050000", "maxOutputTokens": "128000", "task": "chat-completion,responses"},
                "systemMetadata": {
                    "textContextWindow": 1050000,
                    "maxInputTokens": 922000,
                    "maxOutputTokens": 128000,
                    "tasks": {"inferenceTasks": ["chat-completion", "responses"]},
                },
            }

    class _Client:
        def get(self, *_a, **_k):
            return _Resp()

    limits = fmc.fetch_foundry_registry_limits("centralus", "OpenAI", "gpt-6.2-astra", "2026-11-17", client=_Client())
    assert limits is not None
    assert limits["context_window"] == 1_050_000
    assert limits["max_input_tokens"] == 922_000
    assert limits["max_output_tokens"] == 128_000
    assert limits["inference_tasks"] == ["chat-completion", "responses"]

    # Dual-modality gpt-6-luna IS chat-probeable; systemone decision-1-1 is NOT.
    luna = {"id": "gpt-6-luna", "model_name": "gpt-6-luna", "publisher": "OpenAI", "inference_tasks": ["chat-completion", "responses"], "capabilities": {}}
    dec = {"id": "decision-1-1", "model_name": "Microsoft-Decision-1.1", "publisher": "Microsoft", "inference_tasks": [], "capabilities": {"chat_completion": "false"}}
    assert fmc._is_chat_probeable_deployment(luna) is True
    assert fmc._is_chat_probeable_deployment(dec) is False

    # In /api/model-catalog, decision-1-1 stays ONLY in decision_models, never in chat items; gpt-6-luna appears in both.
    entries = gw_models._foundry_entries_from_cached(
        {"deployments": {"gpt-6-luna": luna, "decision-1-1": dec}},
        "openai-compatible", "Azure OpenAI", anthropic=False,
    )
    chat_ids = [e["id"] for e in entries if e.get("modality") != "decisions"]
    dec_ids = [(e["id"], e.get("decision_protocol")) for e in entries if e.get("modality") == "decisions"]
    assert chat_ids == ["gpt-6-luna"]
    assert set(dec_ids) == {("gpt-6-luna", "openai_decisions"), ("decision-1-1", "systemone")}


# --- 9. Review remediation tests (consultant-2 rl-20261215T151411-1a62cc19a392)


def test_probe_thinking_real_httpx_status_error_body_and_request_shape_separation(monkeypatch):
    """Real httpx.Response.raise_for_status() omits the JSON body from str(exc); _error_text must read response.text."""
    sources = []
    _stub_accounted_one_shot(monkeypatch, sources)
    settings = _foundry_settings()

    def fake_post_real_httpx(url, *, headers, json, timeout, **kwargs):
        req = httpx.Request("POST", url)
        if "max_completion_tokens" in json:
            return httpx.Response(
                400, request=req,
                json={"error": {"message": "max_completion_tokens is not supported, use max_tokens"}},
            )
        effort = json["reasoning_effort"]
        if effort in {"none", "minimal", "xhigh", "max"}:
            return httpx.Response(
                400, request=req,
                json={"error": {"message": f"Unsupported value: '{effort}' is not supported for this model"}},
            )
        return httpx.Response(
            200, request=req,
            json={"choices": [{"message": {"role": "assistant", "content": "4"}}]},
        )

    monkeypatch.setattr(httpx, "post", fake_post_real_httpx)
    res = fmc._run_thinking_probe(
        "openai-compatible@azure-openai::gpt-4o-mini",
        settings=settings,
        inference_tasks=["chat-completion"],
    )
    assert res["status"] == "ok"
    assert res["wire"] == "openai_chat_completions"
    assert res["reasoning_efforts"] == ["low", "medium", "high"]
    assert res["reasoning_off_supported"] is False

    # Unrelated 400 request-shape error must be inconclusive (supported=None, status="error"), NEVER cached as ok!
    def fake_post_bad_shape(url, *, headers, json, timeout, **kwargs):
        req = httpx.Request("POST", url)
        return httpx.Response(
            400, request=req,
            json={"error": {"message": "Missing required field: foo"}},
        )

    monkeypatch.setattr(httpx, "post", fake_post_bad_shape)
    res_shape = fmc._run_thinking_probe(
        "openai-compatible@azure-openai::gpt-4o-mini",
        settings=settings,
        inference_tasks=["chat-completion"],
    )
    assert res_shape["status"] == "error"
    assert res_shape["reasoning_efforts"] == []
    assert all(r["supported"] is None and r["status"] == "error" for r in res_shape["results"].values())


def test_probe_thinking_rejects_empty_and_invalid_completion_envelopes(monkeypatch):
    sources = []
    _stub_accounted_one_shot(monkeypatch, sources)
    settings = _foundry_settings()

    # OpenAI Responses: empty {} must be rejected as inconclusive error, NEVER accepted as ok
    monkeypatch.setattr(
        httpx, "post",
        lambda url, **_kw: httpx.Response(200, request=httpx.Request("POST", url), json={}),
    )
    res_empty_resp = fmc._run_thinking_probe(
        "openai-compatible@azure-openai::gpt-5.4", settings=settings, inference_tasks=["responses"],
    )
    assert res_empty_resp["status"] == "error"
    assert res_empty_resp["reasoning_efforts"] == []
    assert all(r["supported"] is None and r["status"] == "error" for r in res_empty_resp["results"].values())

    # OpenAI Responses: incomplete with max_output_tokens IS accepted
    monkeypatch.setattr(
        httpx, "post",
        lambda url, **_kw: httpx.Response(
            200, request=httpx.Request("POST", url),
            json={"status": "incomplete", "output": [], "incomplete_details": {"reason": "max_output_tokens"}},
        ),
    )
    res_trunc = fmc._run_thinking_probe(
        "openai-compatible@azure-openai::gpt-5.4", settings=settings, inference_tasks=["responses"],
    )
    assert res_trunc["status"] == "ok"
    assert "high" in res_trunc["reasoning_efforts"]

    # Anthropic: empty content without terminal stop_reason rejected; with stop_reason="max_tokens" accepted
    monkeypatch.setattr(
        httpx, "post",
        lambda url, **_kw: httpx.Response(200, request=httpx.Request("POST", url), json={"content": []}),
    )
    res_an_empty = fmc._run_thinking_probe("anthropic@azure-anthropic::claude-opus-4-6", settings=settings)
    assert res_an_empty["status"] == "error"

    monkeypatch.setattr(
        httpx, "post",
        lambda url, **_kw: httpx.Response(
            200, request=httpx.Request("POST", url),
            json={"content": [], "stop_reason": "max_tokens"},
        ),
    )
    res_an_ok = fmc._run_thinking_probe("anthropic@azure-anthropic::claude-opus-4-6", settings=settings)
    assert res_an_ok["status"] == "ok"

    # OpenAI Chat: empty {} rejected
    monkeypatch.setattr(
        httpx, "post",
        lambda url, **_kw: httpx.Response(200, request=httpx.Request("POST", url), json={}),
    )
    res_chat_empty = fmc._run_thinking_probe(
        "openai-compatible@azure-openai::gpt-4o-mini", settings=settings, inference_tasks=["chat-completion"],
    )
    assert res_chat_empty["status"] == "error"


@pytest.mark.parametrize("unavailable_status", [404, 405, 501])
def test_probe_thinking_responses_unavailable_falls_back_to_chat_completions(monkeypatch, unavailable_status):
    assert not hasattr(llm_probe, "_FOUNDRY_RESPONSES_PREFIXES")
    sources = []
    _stub_accounted_one_shot(monkeypatch, sources)
    settings = _foundry_settings()
    seen_urls = []

    def fake_post(url, *, headers, json, timeout, **kwargs):
        seen_urls.append(url)
        req = httpx.Request("POST", url)
        if url.endswith("/responses"):
            return httpx.Response(unavailable_status, request=req, json={"error": {"message": "Not found"}})
        assert url.endswith("/chat/completions")
        effort = json["reasoning_effort"]
        if effort in {"none", "minimal", "xhigh", "max"}:
            return httpx.Response(400, request=req, json={"error": {"message": f"unsupported effort {effort}"}})
        return httpx.Response(200, request=req, json={"choices": [{"message": {"role": "assistant", "content": "4"}}]})

    monkeypatch.setattr(httpx, "post", fake_post)
    res = fmc._run_thinking_probe(
        "openai-compatible@azure-openai::gpt-5.4", settings=settings, inference_tasks=["responses"],
    )
    assert any(u.endswith("/responses") for u in seen_urls)
    assert any(u.endswith("/chat/completions") for u in seen_urls)
    assert res["status"] == "ok"
    assert res["wire"] == "openai_chat_completions"
    assert res["reasoning_efforts"] == ["low", "medium", "high"]
    assert res["reasoning_off_supported"] is False


def test_probe_thinking_inherits_parent_usage_scope_across_threads(tmp_path, monkeypatch):
    from ouroboros.usage_accounting import UsageScope, current_usage_scope, usage_scope

    settings = _foundry_settings()
    observed_scopes: list[tuple[str, str]] = []
    one_shot_called = []

    def fake_accounted_send(target, candidate, send, *, source):
        sc = current_usage_scope()
        observed_scopes.append((sc.task_id if sc else "", sc.root_task_id if sc else ""))
        return send(candidate)

    def fake_one_shot(target, candidate, send, *, source):
        one_shot_called.append(source)
        return send(candidate)

    monkeypatch.setattr(llm_probe, "_accounted_send", fake_accounted_send)
    monkeypatch.setattr(llm_probe, "accounted_one_shot", fake_one_shot)
    monkeypatch.setattr(
        httpx, "post",
        lambda url, **_kw: httpx.Response(
            200, request=httpx.Request("POST", url),
            json={"content": [{"type": "text", "text": "4"}]},
        ),
    )

    parent_scope = UsageScope(task_id="turn-1", root_task_id="root-budget-99", category="task", source="main")
    with usage_scope(parent_scope):
        res = fmc._run_thinking_probe(
            "anthropic@azure-anthropic::claude-opus-4-6",
            settings=settings,
            inherit_usage_scope=True,
        )
    assert res["status"] == "ok"
    assert len(observed_scopes) == len(llm_probe._ANTHROPIC_THINKING_LEVELS)
    assert all(pair == ("turn-1", "root-budget-99") for pair in observed_scopes)
    assert one_shot_called == []


def test_refresh_foundry_catalog_handles_save_failure_busy_store_and_probe_counts(tmp_path, monkeypatch):
    settings = _foundry_settings()
    # Seed prior durable state that must stay untouched on save failure
    fmc._save_origin_catalog(
        tmp_path, FOUNDRY_ORIGIN, region="centralus",
        deployments={"prior-dep": {"id": "prior-dep", "model_name": "gpt-5.3", "model_version": "1", "context_window": 200_000}},
        refreshed_at=ce.utc_now_iso(), replace_all=True,
    )

    monkeypatch.setattr(fmc, "fetch_foundry_deployments", lambda o, k, **_kw: ([
        {"id": "gpt-5.4", "model_name": "gpt-5.4", "model_version": "1", "publisher": "OpenAI", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
        {"id": "claude-opus-4-6", "model_name": "claude-opus-4-6", "model_version": "1", "publisher": "Anthropic", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
    ], "centralus"))
    monkeypatch.setattr(fmc, "fetch_foundry_registry_limits", lambda *a, **kw: {
        "registry": "azure-openai", "region": "centralus", "model_name": a[2], "model_version": a[3],
        "context_window": 1_000_000, "max_input_tokens": 1_000_000, "max_output_tokens": 64_000,
        "inference_tasks": ["responses"], "source": "azure_foundry_registry",
    })

    def mixed_probe(model, **_kw):
        if "gpt" in model:
            return {"status": "ok", "wire": "openai_responses", "reasoning_efforts": ["high"], "reasoning_off_supported": False, "results": {}, "probed_at": ce.utc_now_iso(), "error": ""}
        return {"status": "transient_error", "wire": "anthropic_messages", "reasoning_efforts": [], "reasoning_off_supported": False, "results": {}, "probed_at": ce.utc_now_iso(), "error": "HTTP 429"}

    monkeypatch.setattr(fmc, "_run_thinking_probe", mixed_probe)

    # 1. _save -> False must return saved=False, ok=False, preserve prior state
    monkeypatch.setattr(ce, "_save", lambda *_a, **_kw: False)
    res_fail = fmc.refresh_foundry_catalog(tmp_path, settings=settings, probe_thinking=True)
    assert res_fail["saved"] is False
    assert res_fail["ok"] is False
    assert res_fail["probed_attempted"] == 2
    assert res_fail["probed_confirmed"] == 1
    assert res_fail["probed_failed"] == 1
    assert res_fail["probed"] == 1
    assert any("persist" in e.lower() for e in res_fail["errors"])
    assert fmc.read_cached_foundry_deployment(tmp_path, FOUNDRY_ORIGIN, "prior-dep") is not None

    # 2. _store_transaction -> TimeoutError must return saved=False, ok=False, preserve prior state
    monkeypatch.undo()
    monkeypatch.setattr(fmc, "fetch_foundry_deployments", lambda o, k, **_kw: ([
        {"id": "gpt-5.4", "model_name": "gpt-5.4", "model_version": "1", "publisher": "OpenAI", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
    ], "centralus"))
    monkeypatch.setattr(fmc, "fetch_foundry_registry_limits", lambda *a, **kw: None)
    def busy_tx(_root):
        raise TimeoutError("store locked")
    monkeypatch.setattr(ce, "_store_transaction", busy_tx)
    res_busy = fmc.refresh_foundry_catalog(tmp_path, settings=settings, probe_thinking=False)
    assert res_busy["saved"] is False
    assert res_busy["ok"] is False
    assert any("TimeoutError" in e for e in res_busy["errors"])
    assert fmc.read_cached_foundry_deployment(tmp_path, FOUNDRY_ORIGIN, "prior-dep") is not None


def test_lazy_probe_cas_revision_never_resurrects_pruned_deployment(tmp_path, monkeypatch):
    settings = _foundry_settings()
    # Initial full refresh seeds old-dep + gpt-5.4 at revision=1, listing_complete=True
    phase = {"step": 1}

    def fake_deps(origin, api_key, **_kw):
        if phase["step"] == 1:
            return ([
                {"id": "old-dep", "model_name": "gpt-5.3", "model_version": "1", "publisher": "OpenAI", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
                {"id": "gpt-5.4", "model_name": "gpt-5.4", "model_version": "1", "publisher": "OpenAI", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
            ], "centralus")
        return ([
            {"id": "gpt-5.4", "model_name": "gpt-5.4", "model_version": "1", "publisher": "OpenAI", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
        ], "centralus")

    monkeypatch.setattr(fmc, "fetch_foundry_deployments", fake_deps)
    monkeypatch.setattr(
        fmc, "fetch_foundry_registry_limits",
        lambda *a, **kw: {"context_window": 1050000, "max_input_tokens": 922000, "max_output_tokens": 128000},
    )

    init = fmc.refresh_foundry_catalog(tmp_path, settings=settings, probe_thinking=False)
    assert init["ok"] is True and init["saved"] is True
    cat1 = fmc.read_cached_foundry_catalog(tmp_path, FOUNDRY_ORIGIN)
    assert cat1["revision"] == 1 and cat1["listing_complete"] is True

    # Pause a lazy probe for old-dep mid-flight while an explicit refresh prunes old-dep (bumping revision -> 2)
    entered = threading.Event()
    release = threading.Event()

    def slow_probe(model, **_kw):
        entered.set()
        release.wait(timeout=5.0)
        return {"status": "ok", "wire": "openai_responses", "reasoning_efforts": ["high"], "reasoning_off_supported": False, "results": {}, "probed_at": ce.utc_now_iso(), "error": ""}

    monkeypatch.setattr(fmc, "_run_thinking_probe", slow_probe)
    lazy_out = []
    t = threading.Thread(target=lambda: lazy_out.append(fmc.ensure_foundry_model_cataloged(
        tmp_path, model="openai-compatible@azure-openai::old-dep",
        base_url=FOUNDRY_OPENAI_BASE, api_key="az-key-123", provider="openai-compatible",
        settings=settings, probe_thinking=True, allow_fetch=True,
    )))
    t.start()
    assert entered.wait(timeout=5.0)

    phase["step"] = 2
    pruned_res = fmc.refresh_foundry_catalog(tmp_path, settings=settings, probe_thinking=False)
    assert pruned_res["ok"] is True and "old-dep" in pruned_res["pruned"]
    assert fmc.read_cached_foundry_catalog(tmp_path, FOUNDRY_ORIGIN)["revision"] == 2

    release.set()
    t.join(timeout=5.0)
    assert lazy_out == [None]
    assert fmc.read_cached_foundry_deployment(tmp_path, FOUNDRY_ORIGIN, "old-dep") is None
    assert fmc.read_cached_foundry_catalog(tmp_path, FOUNDRY_ORIGIN)["revision"] == 2


def test_foundry_evidence_bridges_stay_strictly_passive_and_lazy_sets_listing_incomplete(tmp_path, monkeypatch):
    def forbidden(*_a, **_kw):
        raise AssertionError("foundry_window_evidence / foundry_response_limit must never perform network discovery")

    monkeypatch.setattr(fmc, "ensure_foundry_model_cataloged", forbidden)
    monkeypatch.setattr(fmc, "fetch_foundry_deployments", forbidden)

    assert fmc.foundry_window_evidence(
        tmp_path, provider="openai-compatible", model="openai-compatible@azure-openai::gpt-5.4",
        base_url=FOUNDRY_OPENAI_BASE, fp="fp1", allow_fetch=True, api_key="k",
    ) is None
    assert fmc.foundry_response_limit(
        tmp_path, provider="openai-compatible", model="openai-compatible@azure-openai::gpt-5.4",
        base_url=FOUNDRY_OPENAI_BASE, fp="fp1", allow_fetch=True, api_key="k",
    ) is None

    # Cold lazy write marks listing_complete=False so ensure_foundry_origin_cataloged still fetches full list
    monkeypatch.undo()
    dep_calls = 0
    def fake_deps(origin, api_key, **_kw):
        nonlocal dep_calls
        dep_calls += 1
        return ([
            {"id": "gpt-5.4", "model_name": "gpt-5.4", "model_version": "1", "publisher": "OpenAI", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
            {"id": "claude-opus-4-6", "model_name": "claude-opus-4-6", "model_version": "1", "publisher": "Anthropic", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
        ], "centralus")

    monkeypatch.setattr(fmc, "fetch_foundry_deployments", fake_deps)
    monkeypatch.setattr(fmc, "fetch_foundry_registry_limits", lambda *a, **kw: None)

    fmc.ensure_foundry_model_cataloged(
        tmp_path, model="openai-compatible@azure-openai::gpt-5.4",
        base_url=FOUNDRY_OPENAI_BASE, api_key="k", provider="openai-compatible",
    )
    partial = fmc.read_cached_foundry_catalog(tmp_path, FOUNDRY_ORIGIN)
    assert partial["listing_complete"] is False and dep_calls == 1

    full = fmc.ensure_foundry_origin_cataloged(tmp_path, origin=FOUNDRY_ORIGIN, api_key="k")
    assert full["listing_complete"] is True and dep_calls == 2
    assert set(full["deployments"]) == {"gpt-5.4", "claude-opus-4-6"}


def test_refresh_foundry_catalog_records_scoped_image_input_evidence(tmp_path, monkeypatch):
    from ouroboros import vision_routing

    monkeypatch.setattr(ce, "canonical_evidence_root", lambda: tmp_path)
    settings = _foundry_settings()
    monkeypatch.setattr(fmc, "fetch_foundry_deployments", lambda o, k, **_kw: ([
        {"id": "gpt-5.4", "model_name": "gpt-5.4", "model_version": "1", "publisher": "OpenAI", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
        {"id": "claude-text", "model_name": "claude-text", "model_version": "1", "publisher": "Anthropic", "sku": None, "capabilities": {}, "api_source": "foundry_v1"},
    ], "centralus"))

    def fake_reg(region, publisher, model_name, model_version, **_kw):
        mods = ["text", "image"] if publisher == "OpenAI" else ["text"]
        return {
            "registry": "azure-openai" if publisher == "OpenAI" else "azureml-anthropic",
            "region": region, "model_name": model_name, "model_version": model_version,
            "context_window": 1_000_000, "max_input_tokens": 1_000_000, "max_output_tokens": 64_000,
            "inference_tasks": ["responses"], "input_modalities": mods, "source": "azure_foundry_registry",
        }

    monkeypatch.setattr(fmc, "fetch_foundry_registry_limits", fake_reg)

    res = fmc.refresh_foundry_catalog(tmp_path, settings=settings, probe_thinking=False)
    assert res["ok"] is True and res["saved"] is True

    store = ce._read(tmp_path).get("image_input") or {}
    oa_scope = vision_routing.image_route_scope({"provider": "openai-compatible", "base_url": FOUNDRY_OPENAI_BASE, "api_key": "az-key-123"})
    an_scope = vision_routing.image_route_scope({"provider": "anthropic", "base_url": FOUNDRY_ANTHROPIC_BASE, "api_key": "az-key-123"})
    assert store[oa_scope]["models"]["gpt-5.4"] is True
    assert store[an_scope]["models"]["claude-text"] is False


def test_record_copilot_catalog_snapshot_and_preread_evidence_data(tmp_path, monkeypatch):
    copilot_base = "https://api.business.githubcopilot.com"
    payload = {
        "data": [
            {
                "id": "gpt-6.2-sol",
                "capabilities": {
                    "tokenizer": "o200k",
                    "limits": {
                        "max_context_window_tokens": 1_050_000,
                        "max_prompt_tokens": 922_000,
                        "max_output_tokens": 128_000,
                        "max_non_streaming_output_tokens": 32_000,
                    },
                    "supports": {"reasoning_effort": ["low", "medium", "high", "xhigh"]},
                },
                "billing": {
                    "token_prices": {
                        "default": {"max_prompt_tokens": 272_000, "input_price": 1, "output_price": 2, "batch_size": 1000},
                        "long_context": {"max_prompt_tokens": 922_000, "input_price": 2, "output_price": 4, "batch_size": 1000},
                    }
                },
            },
            {"id": "dup-id", "capabilities": {"limits": {"max_context_window_tokens": 100_000}}},
            {"id": "dup-id", "capabilities": {"limits": {"max_context_window_tokens": 200_000}}},
        ]
    }
    tx_count = 0
    orig_tx = ce._store_transaction

    def counted_tx(root):
        nonlocal tx_count
        tx_count += 1
        return orig_tx(root)

    monkeypatch.setattr(ce, "_store_transaction", counted_tx)
    stored = ce.record_copilot_catalog_snapshot(tmp_path, base_url=copilot_base, api_key="cop-key", payload=payload)
    assert stored == 1
    assert tx_count == 1  # single atomic transaction

    # Read back using pre-read evidence_data (zero calls to ce._read!)
    snapshot = ce._read(tmp_path)
    monkeypatch.setattr(ce, "_read", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must use pre-read evidence_data")))

    for model_spelling in ("openai-compatible::gpt-6.2-sol", "openai-compatible@github-copilot::gpt-6.2-sol"):
        caps = fmc.read_cached_route_capabilities(
            tmp_path, provider="openai-compatible", model=model_spelling,
            base_url=copilot_base, api_key="cop-key", evidence_data=snapshot,
        )
        assert caps["context_window"] == 1_050_000
        assert caps["max_input_tokens"] == 922_000
        assert caps["max_output_tokens"] == 128_000
        assert caps["pricing_tiers"] == {"default": 272_000, "long_context": 922_000}
        assert caps["reasoning_efforts"] == ["low", "medium", "high", "xhigh"]
        assert caps["reasoning_off_supported"] is False
        assert caps["capability_source"] == "copilot_catalog"


@pytest.mark.parametrize("excluded_task", [
    {"type": "task", "actor_id": "scheduler"},
    {"type": "task", "initiator": "scheduler"},
    {"type": "task", "session_id": "schedule-daily-check"},
    {"type": "task", "actor_id": "consciousness"},
    {"type": "task", "initiator": "evolution"},
    {"type": "consciousness"},
    {"type": "task", "task_metadata": {"actor_id": "scheduler", "delegation_role": "main"}},
    {"type": "task", "delegation_role": "subagent"},
])
def test_context_fit_excludes_automated_tasks_from_lazy_foundry_discovery(tmp_path, monkeypatch, excluded_task):
    from ouroboros import context_fit

    settings = _foundry_settings()
    fake_route = {
        "provider": "openai-compatible",
        "model": "openai-compatible@azure-openai::gpt-5.4",
        "base_url": FOUNDRY_OPENAI_BASE,
        "use_local": False,
        "model_role": "main",
        "room_primary": None,
        "options": {},
    }
    monkeypatch.setattr(context_fit, "_context_route", lambda _t: (dict(fake_route), settings))
    monkeypatch.setattr(ce, "probe", lambda *_a, **_kw: ce.CapabilityEvidence(0, ce.STATUS_UNPROBEABLE, ce.SOURCE_NONE, "fp"))
    calls = []
    monkeypatch.setattr(fmc, "ensure_foundry_model_cataloged", lambda *a, **kw: calls.append(kw))

    context_fit.resolve_context_fit_route(excluded_task, allow_fetch=True)
    assert calls == []


def test_context_fit_interactive_owner_main_turn_inherits_usage_scope(tmp_path, monkeypatch):
    from ouroboros import context_fit

    settings = _foundry_settings()
    fake_route = {
        "provider": "openai-compatible",
        "model": "openai-compatible@azure-openai::gpt-5.4",
        "base_url": FOUNDRY_OPENAI_BASE,
        "use_local": False,
        "model_role": "main",
        "room_primary": None,
        "options": {},
    }
    monkeypatch.setattr(context_fit, "_context_route", lambda _t: (dict(fake_route), settings))
    monkeypatch.setattr(ce, "probe", lambda *_a, **_kw: ce.CapabilityEvidence(0, ce.STATUS_UNPROBEABLE, ce.SOURCE_NONE, "fp"))
    calls = []
    monkeypatch.setattr(fmc, "ensure_foundry_model_cataloged", lambda *a, **kw: calls.append(kw))

    context_fit.resolve_context_fit_route(
        {"type": "task", "actor_id": "main", "initiator": "owner", "session_id": "web-session-1"},
        allow_fetch=True,
    )
    assert len(calls) == 1
    assert calls[0]["probe_thinking"] is True
    assert calls[0]["allow_fetch"] is True
    assert calls[0]["inherit_usage_scope"] is True


def test_wave2_foundry_and_probe_edge_cases(tmp_path, monkeypatch):
    """Covers malformed HTTP 200 non-pruning, Registry unavailability, targeted CAS, Presence exclusion,
    budget/content-filter/empty-message probe guards, contextvars propagation, and /models image fallback."""
    import contextvars
    from ouroboros import context_fit

    # 1. Malformed HTTP 200 payload returns None and never prunes prior deployments.
    assert fmc._parse_deployments({"unexpected": "shape"}, api_source="foundry_v1") is None
    assert fmc._parse_deployments("not-a-dict", api_source="foundry_v1") is None
    assert fmc._parse_deployments({"value": []}, api_source="foundry_v1") == []

    # 2. llm_probe refusal/envelope guards.
    assert llm_probe._is_effort_rejection_text("thinking budget exceeds max_tokens") is False
    assert llm_probe._is_effort_rejection_text("Unsupported value 'xhigh' for reasoning.effort") is True
    assert llm_probe._openai_responses_thinking_accepted(
        {"status": "incomplete", "incomplete_details": {"reason": "content_filter"}, "output": [{"type": "message"}]},
        "high",
    )[0] is None
    assert llm_probe._openai_chat_thinking_accepted({"choices": [{"message": {}}]}, "high")[0] is None

    # 3. Presence / non-owner turns never trigger lazy Foundry discovery.
    assert context_fit._is_interactive_owner_main_turn({"type": "presence", "actor_id": "main"}) is False
    assert context_fit._is_interactive_owner_main_turn({"type": "task", "presence_binding": "discord:1"}) is False
    assert context_fit._is_interactive_owner_main_turn({"type": "task", "origin": {"owner_ingress": False}}) is False
    assert context_fit._is_interactive_owner_main_turn({"type": "task", "origin": {"owner_ingress": True}}) is True

    # 4. Per-trial contextvars propagation when inherit_usage_scope=True.
    marker = contextvars.ContextVar("probe_dispatch_marker", default="")
    seen_markers = []
    tok = marker.set("owner-turn-control")
    try:
        def fake_send(target, candidate, send, *, source):
            seen_markers.append(marker.get())
            return {"status": "completed", "output": [{"type": "message", "content": [{"text": "4"}]}]}

        monkeypatch.setattr(llm_probe, "_accounted_send", fake_send)
        monkeypatch.setattr(llm_probe, "current_usage_scope", lambda: llm_probe.UsageScope(task_id="t1", root_task_id="r1"))
        res = llm_probe.probe_thinking_capabilities(
            {"provider": "openai-compatible", "model": "openai-compatible@azure-openai::gpt-6.2-sol",
             "resolved_model": "gpt-6.2-sol", "base_url": FOUNDRY_OPENAI_BASE, "api_key": "k"},
            settings=_foundry_settings(),
            inherit_usage_scope=True,
        )
        assert res["status"] == "ok"
        assert seen_markers and all(m == "owner-turn-control" for m in seen_markers)
    finally:
        marker.reset(tok)

    # 5. Targeted refresh advances revision + row-version CAS blocks stale lazy overwrite.
    saved1 = fmc._save_origin_catalog(
        tmp_path, FOUNDRY_ORIGIN, region="centralus",
        deployments={"dep-a": {"id": "dep-a", "model_name": "m", "model_version": "1"}},
        refreshed_at="2026-12-15T00:00:00+00:00", replace_all=False,
    )
    assert saved1 is not None and saved1["revision"] == 1
    saved2 = fmc._save_origin_catalog(
        tmp_path, FOUNDRY_ORIGIN, region="centralus",
        deployments={"dep-a": {"id": "dep-a", "model_name": "m", "model_version": "2"}},
        refreshed_at="2026-12-15T00:01:00+00:00", replace_all=False,
    )
    assert saved2 is not None and saved2["revision"] == 2
    stale = fmc._save_origin_catalog(
        tmp_path, FOUNDRY_ORIGIN, region="centralus",
        deployments={"dep-a": {"id": "dep-a", "model_name": "m", "model_version": "1"}},
        refreshed_at="2026-12-15T00:02:00+00:00", replace_all=False,
        expected_revision=1, expected_row_versions={"dep-a": ("m", "1")},
    )
    assert stale is None
    assert fmc.read_cached_foundry_deployment(tmp_path, FOUNDRY_ORIGIN, "dep-a")["model_version"] == "2"


