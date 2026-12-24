"""Provider catalog discovery, shared by saved pickers and request-local drafts.

Only saved discovery opts into image evidence for compatible, Anthropic and
DeepSeek catalogs. Record their already-fetched rows off the event loop through
the existing evidence owner, before reducing them to the public picker shape.
Draft onboarding and Provider Test never opt in, even with saved credentials.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

from ouroboros.config import DATA_DIR, load_settings
from ouroboros.decision_models import (
    AZURE_DEPLOYMENTS_API_VERSION, azure_foundry_origin as _azure_foundry_origin,
    foundry_decision_protocol, listed_decision_protocol,
)
from ouroboros.net_transport import ExtraCaBundleError, extra_ca_bundle, verify_kwargs
from ouroboros.gateway._helpers import json_error, json_exception, request_drive_root
from ouroboros.observability import redact_projection
from ouroboros.provider_connections import (
    connection_configured, connection_display, connection_routes, connection_rows, find_row,
)
from ouroboros.provider_models import (
    ALL_PROVIDER_CREDENTIAL_KEYS, ACTIVE_MODEL_SETTING_KEYS, ANTHROPIC_BASE_URL, BUILTIN_CONNECTION,
    COMPATIBLE_LEGACY_PAIR, CONNECTIONS_KEY, DIRECT_PROVIDER_DEFAULTS, OPENROUTER_DEFAULTS,
    PROVIDER_KINDS, choice_error, connection_id, parse_model_route, resolve_anthropic_base_url,
)

log = logging.getLogger(__name__)

_CATALOG_HTTP_TIMEOUT_SEC = 20.0


def _provider_label_from_model_id(model_id: str) -> str:
    prefix = str(model_id or "").split("/", 1)[0].strip().lower()
    return {
        "anthropic": "Anthropic", "openai": "OpenAI", "google": "Google", "meta-llama": "Meta",
        "x-ai": "xAI", "qwen": "Qwen", "mistralai": "Mistral", "deepseek": "DeepSeek",
        "z-ai": "Z.ai (GLM)", "perplexity": "Perplexity",
    }.get(prefix, prefix.title() if prefix else "Other")


def _tagged_model_value(provider_id: str, model_id: str) -> str:
    model_value = str(model_id or "").strip()
    return model_value if provider_id == "openrouter" else f"{provider_id}::{model_value}"


def _build_model_catalog_entry(
    provider_id: str, provider_label: str, model_id: str, display_name: str, source: str | None = None,
) -> dict:
    raw_id = str(model_id or "").strip()
    name = str(display_name or "").strip() or raw_id
    source_label = source or provider_label
    return {
        "provider_id": provider_id, "provider": provider_label, "source": source_label,
        "id": raw_id, "name": name, "value": _tagged_model_value(provider_id, raw_id),
        "label": f"{source_label} · {name}",
    }


def _pos_int(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _copilot_catalog_version() -> str:
    try:
        from ouroboros.copilot_model_limits import CATALOG_VERSION
        return str(CATALOG_VERSION or "2026-08-01")
    except Exception:
        return "2026-08-01"


def _copilot_item_caps(item: dict) -> dict:
    try:
        from ouroboros.copilot_model_limits import catalog_item_capabilities
        raw = catalog_item_capabilities(item) or {}
    except (ImportError, AttributeError):
        return {}
    out: dict = {}
    for key in ("context_window", "max_input_tokens", "max_output_tokens"):
        if _pos_int(raw.get(key)):
            out[key] = int(raw[key])
    if isinstance(raw.get("pricing_tiers"), dict):
        if tiers := {str(k): int(v) for k, v in raw["pricing_tiers"].items() if _pos_int(v)}:
            out["pricing_tiers"] = tiers
    if isinstance(raw.get("reasoning_efforts"), list) and raw["reasoning_efforts"]:
        out["reasoning_efforts"] = [str(x).strip().lower() for x in raw["reasoning_efforts"] if str(x).strip()]
    if isinstance(raw.get("reasoning_off_supported"), bool):
        out["reasoning_off_supported"] = raw["reasoning_off_supported"]
    if out:
        out["capability_source"] = str(raw.get("capability_source") or "copilot_catalog")
    return out


async def _fetch_openrouter_model_catalog(client: httpx.AsyncClient, api_key: str) -> list[dict]:
    response = await client.get("https://openrouter.ai/api/v1/models", headers={"Authorization": f"Bearer {api_key}"})
    response.raise_for_status()
    models: list[dict] = []
    for item in (response.json().get("data", []) or []):
        model_id = str(item.get("id", "") or "").strip()
        if not model_id or "/" not in model_id:
            continue
        models.append(_build_model_catalog_entry(
            "openrouter", _provider_label_from_model_id(model_id), model_id,
            str(item.get("name", "") or "").strip() or model_id.split("/", 1)[1], source="OpenRouter",
        ))
    return models


def _decision_entry(entry: dict, protocol: str) -> dict:
    """A Decisions-modality model: listed apart from chat pickers (``decision_models``)."""
    return {**entry, "modality": "decisions", "decision_protocol": protocol}


def _is_anthropic_foundry_deployment(item: dict) -> bool:
    model_name = str(item.get("model") or item.get("model_name") or item.get("id") or "").strip().lower()
    return str(item.get("publisher") or "").strip().lower() == "anthropic" or model_name.startswith("claude") or "anthropic" in model_name


def _foundry_item_caps(dep: dict, cached: dict) -> dict:
    out: dict = {}
    for key, alt in (("context_window", "max_context_window"), ("max_input_tokens", ""), ("max_output_tokens", "")):
        if val := _pos_int(dep.get(key)) or (_pos_int(dep.get(alt)) if alt else 0):
            out[key] = val
    if isinstance(dep.get("pricing_tiers"), dict):
        if tiers := {str(k): int(v) for k, v in dep["pricing_tiers"].items() if _pos_int(v)}:
            out["pricing_tiers"] = tiers
    if isinstance(dep.get("reasoning_efforts"), list):
        out["reasoning_efforts"] = [str(x).strip().lower() for x in dep["reasoning_efforts"] if str(x).strip()]
    if isinstance(dep.get("reasoning_off_supported"), bool):
        out["reasoning_off_supported"] = dep["reasoning_off_supported"]
    probe_ok = isinstance(dep.get("thinking_probe"), dict) and dep["thinking_probe"].get("status") == "ok"
    out["capability_source"] = str(dep.get("capability_source") or cached.get("capability_source") or (
        "foundry_catalog" if probe_ok or "reasoning_efforts" in out else "foundry_catalog_unprobed"
    )).strip()
    observed = (dep.get("observed_at") or dep.get("limits_observed_at")
                or (dep.get("thinking_probe") or {}).get("probed_at")
                or cached.get("observed_at") or cached.get("refreshed_at"))
    if isinstance(observed, str) and observed.strip():
        out["observed_at"] = observed.strip()
    return out


def _foundry_cached_dep_map(cached: dict | None) -> dict[str, dict]:
    raw = cached.get("deployments") if isinstance(cached, dict) else None
    if isinstance(raw, dict):
        return {d: {**v, "id": d} for k, v in raw.items() if isinstance(v, dict) and (d := str(v.get("id") or v.get("deployment_id") or k).strip())}
    if isinstance(raw, list):
        return {d: v for v in raw if isinstance(v, dict) and (d := str(v.get("id") or v.get("deployment_id") or "").strip())}
    return {}


def _overlay_foundry_caps(entry: dict, dep_id: str, cached: dict | None, cached_deps: dict[str, dict], use_cache: bool) -> dict:
    if dep := cached_deps.get(dep_id):
        entry.update(_foundry_item_caps(dep, cached or {}))
    elif use_cache:
        entry["capability_source"] = "foundry_catalog_unprobed"
    return entry


def _foundry_entries_from_cached(cached: dict, provider_id: str, provider_label: str, *, anthropic: bool) -> list[dict]:
    models: list[dict] = []
    for dep in _foundry_cached_dep_map(cached).values():
        dep_id = str(dep.get("id") or dep.get("deployment_id") or "").strip()
        if not dep_id or str(dep.get("status") or "succeeded").strip().lower() not in {"", "succeeded", "active"} or anthropic != _is_anthropic_foundry_deployment(dep):
            continue
        entry = {**_build_model_catalog_entry(provider_id, provider_label, dep_id, dep_id), **_foundry_item_caps(dep, cached)}
        if anthropic:
            models.append(entry)
            continue
        base_model = str(dep.get("model") or dep.get("model_name") or dep_id).strip()
        if protocol := foundry_decision_protocol(base_model):
            models.append(_decision_entry(entry, protocol))
        caps = dep.get("capabilities") if isinstance(dep.get("capabilities"), dict) else {}
        tasks = [str(t).strip().lower() for t in (dep.get("inference_tasks") or []) if str(t).strip()]
        chat_false = dep.get("chat_completion") is False or str(caps.get("chat_completion")).strip().lower() == "false"
        embed_true = dep.get("embeddings") is True or str(caps.get("embeddings")).strip().lower() == "true"
        if chat_false or embed_true or protocol == "systemone":
            continue
        if (tasks and not ({"chat-completion", "responses", "messages"} & set(tasks))) or (
            not tasks and (_is_likely_non_chat_probe_model(base_model) or "decision" in base_model.lower())
        ):
            continue
        models.append(entry)
    return models


async def _load_foundry_cached(drive_root, origin: str) -> dict | None:
    try:
        import ouroboros.foundry_model_catalog as fmc
    except ImportError:
        return None
    cached = await asyncio.to_thread(fmc.read_cached_foundry_catalog, drive_root if drive_root is not None else DATA_DIR, origin)
    return cached if isinstance(cached, dict) else None


async def _fetch_azure_foundry_deployments(client: httpx.AsyncClient, origin: str, api_key: str) -> list[dict] | None:
    headers = {"api-key": api_key} if str(api_key or "").strip() else None
    response = await client.get(f"{origin}/openai/deployments?api-version={AZURE_DEPLOYMENTS_API_VERSION}", headers=headers)
    if getattr(response, "status_code", 200) == 404:
        return None
    response.raise_for_status()
    return [
        item for item in ((response.json() or {}).get("data", []) or [])
        if isinstance(item, dict) and str(item.get("id") or "").strip()
        and str(item.get("status") or "succeeded").strip().lower() == "succeeded"
    ]


async def _fetch_azure_foundry_model_meta(client: httpx.AsyncClient, origin: str, api_key: str) -> dict[str, dict]:
    headers = {"api-key": api_key} if str(api_key or "").strip() else None
    try:
        response = await client.get(f"{origin}/openai/v1/models", headers=headers)
        if getattr(response, "status_code", 200) != 200:
            return {}
        return {str(i.get("id") or "").strip(): i for i in ((response.json() or {}).get("data", []) or []) if isinstance(i, dict) and i.get("id")}
    except Exception:
        return {}


async def _fetch_openai_compatible_model_catalog(
    client: httpx.AsyncClient,
    provider_id: str,
    provider_label: str,
    api_key: str,
    base_url: str,
    *,
    record_image_input: bool = False,
    drive_root=None,
    use_cache: bool = False,
    persist_copilot_snapshot: bool = False,
    copilot_snapshot_status: dict | None = None,
) -> list[dict]:
    api_root = str(base_url or "").rstrip("/")
    if not api_root:
        return []

    origin = _azure_foundry_origin(api_root, expected_suffix="/openai/v1") if provider_id == "openai-compatible" else ""
    if origin:
        cached = await _load_foundry_cached(drive_root, origin) if use_cache else None
        if use_cache and cached is not None and cached.get("listing_complete") is True:
            return _foundry_entries_from_cached(cached, provider_id, provider_label, anthropic=False)
        deployments = await _fetch_azure_foundry_deployments(client, origin, api_key)
        if deployments is not None:
            meta_by_id = await _fetch_azure_foundry_model_meta(client, origin, api_key)
            cached_deps = _foundry_cached_dep_map(cached)
            models: list[dict] = []
            matched_rows: list[dict] = []
            for item in deployments:
                if _is_anthropic_foundry_deployment(item):
                    continue
                dep_id = str(item.get("id") or "").strip()
                base_model = str(item.get("model") or dep_id).strip()
                entry = _overlay_foundry_caps(
                    _build_model_catalog_entry(provider_id, provider_label, dep_id, dep_id),
                    dep_id, cached, cached_deps, use_cache,
                )
                if protocol := foundry_decision_protocol(base_model):
                    models.append(_decision_entry(entry, protocol))
                meta = meta_by_id.get(base_model) or meta_by_id.get(dep_id) or {}
                caps = meta.get("capabilities")
                if isinstance(caps, dict):
                    if caps.get("chat_completion") is False or caps.get("embeddings") is True:
                        continue
                elif _is_likely_non_chat_probe_model(base_model) or "decision" in base_model.lower():
                    continue
                if meta:
                    matched_rows.append({**meta, "id": dep_id})
                models.append(entry)
            if record_image_input and matched_rows:
                from ouroboros.vision_routing import record_catalog_image_input
                await asyncio.to_thread(
                    record_catalog_image_input, provider_id, api_root, matched_rows,
                    source=f"the {provider_label} /models catalog", api_key=api_key,
                )
            return models

    from ouroboros.net_transport import copilot_compatible_headers
    is_copilot = "githubcopilot.com" in api_root.lower()
    base_headers = dict(copilot_compatible_headers(api_root, api_key) or {})
    if is_copilot:
        base_headers["X-GitHub-Api-Version"] = _copilot_catalog_version()
    headers = ({**base_headers, "Authorization": f"Bearer {api_key}"} if str(api_key or "").strip()
               else (base_headers or None))
    response = await client.get(f"{api_root}/models", headers=headers)
    response.raise_for_status()
    payload = response.json()
    raw_models = (payload.get("data", []) or []) if isinstance(payload, dict) else []

    if record_image_input:
        from ouroboros.vision_routing import record_catalog_image_input
        await asyncio.to_thread(record_catalog_image_input, provider_id, api_root, raw_models,
                                source=f"the {provider_label} /models catalog", api_key=api_key if headers else "")
    if persist_copilot_snapshot and is_copilot and isinstance(payload, dict):
        from ouroboros import capability_evidence as ce
        if callable(record_copilot := getattr(ce, "record_copilot_catalog_snapshot", None)):
            try:
                stored = await asyncio.to_thread(
                    record_copilot, drive_root if drive_root is not None else DATA_DIR,
                    base_url=api_root, api_key=api_key, payload=payload, raise_on_error=True,
                )
                if copilot_snapshot_status is not None:
                    copilot_snapshot_status["attempted"] = True
                    copilot_snapshot_status["stored"] = int(copilot_snapshot_status.get("stored") or 0) + int(stored or 0)
            except Exception as exc:
                log.warning("copilot_catalog_snapshot_failed error=%s", exc)
                if copilot_snapshot_status is not None:
                    copilot_snapshot_status["attempted"] = True
                    copilot_snapshot_status["saved"] = False
                    copilot_snapshot_status.setdefault("errors", []).append(
                        f"Copilot capability snapshot could not be saved ({type(exc).__name__}: {exc})"
                    )

    models = []
    for item in raw_models:
        model_id = str(item.get("id", "") or "").strip()
        if not model_id:
            continue
        entry = _build_model_catalog_entry(provider_id, provider_label, model_id,
                                           str(item.get("name", "") or "").strip() or model_id)
        caps = item.get("capabilities")
        if is_copilot:
            if protocol := listed_decision_protocol(item):
                models.append(_decision_entry(entry, protocol))
            if isinstance(caps, dict) and str(caps.get("type") or "").strip().lower() == "embeddings":
                continue
            endpoints = item.get("supported_endpoints")
            if isinstance(endpoints, list) and endpoints and not ({"/chat/completions", "/responses"} & set(endpoints)):
                continue
            entry.update(_copilot_item_caps(item))
        elif isinstance(caps, dict) and caps.get("chat_completion") is False:
            continue
        models.append(entry)
    return models


async def _fetch_anthropic_model_catalog(
    client: httpx.AsyncClient,
    api_key: str,
    *,
    base_url: str = "",
    record_image_input: bool = False,
    drive_root=None,
    use_cache: bool = False,
) -> list[dict]:
    api_root = resolve_anthropic_base_url(base_url)
    origin = _azure_foundry_origin(api_root, expected_suffix="/anthropic/v1")
    if origin:
        cached = await _load_foundry_cached(drive_root, origin) if use_cache else None
        if use_cache and cached is not None and cached.get("listing_complete") is True:
            return _foundry_entries_from_cached(cached, "anthropic", "Anthropic", anthropic=True)
        deployments = await _fetch_azure_foundry_deployments(client, origin, api_key)
        if deployments is not None:
            cached_deps = _foundry_cached_dep_map(cached)
            return [
                _overlay_foundry_caps(_build_model_catalog_entry("anthropic", "Anthropic", d, d), d, cached, cached_deps, use_cache)
                for item in deployments if _is_anthropic_foundry_deployment(item) and (d := str(item["id"]).strip())
            ]

    response = await client.get(f"{api_root}/models", headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"})
    response.raise_for_status()
    raw_models = (response.json().get("data", []) or [])
    if record_image_input:
        from ouroboros.vision_routing import record_catalog_image_input
        await asyncio.to_thread(record_catalog_image_input, "anthropic", api_root,
                                raw_models, source="the Anthropic /models catalog", api_key=api_key)
    return [
        _build_model_catalog_entry(
            "anthropic", "Anthropic", model_id,
            str(item.get("display_name", "") or item.get("name", "") or "").strip() or model_id,
        )
        for item in raw_models if (model_id := str(item.get("id", "") or "").strip())
    ]


async def _fetch_gigachat_model_catalog(
    credentials: str, scope: str, base_url: str, verify_ssl_certs: bool, user: str = "", password: str = "",
) -> list[dict]:
    """List GigaChat models via the native async ``gigachat`` client."""
    from gigachat import GigaChatAsyncClient

    kwargs: dict = {"scope": scope or "GIGACHAT_API_PERS", "verify_ssl_certs": verify_ssl_certs}
    if bundle := extra_ca_bundle():
        kwargs["ca_bundle_file"] = bundle
    for key, val in (("credentials", credentials), ("user", user), ("password", password), ("base_url", base_url)):
        if val:
            kwargs[key] = val
    async with GigaChatAsyncClient(**kwargs) as client:
        result = await client.aget_models()
    return [_build_model_catalog_entry("gigachat", "GigaChat", mid, mid)
            for m in (getattr(result, "data", None) or []) if (mid := str(getattr(m, "id_", "") or "").strip())]


# The catalog label of each kind's built-in items (OpenRouter items carry their vendor).
_CATALOG_LABELS = {"openai": "OpenAI", "minimax": "MiniMax", "deepseek": "DeepSeek", "zai": "Z.ai (GLM)",
                   "openai-compatible": "OpenAI Compatible", "cloudru": "Cloud.ru"}


def _connection_loader(
    kind: str, target: dict, record_image_input: bool, *, drive_root=None, use_cache: bool = False,
    persist_copilot_snapshot: bool = False, copilot_snapshot_status: dict | None = None,
):
    """The live ``/models`` read of one connection, from its resolved target (key and endpoint)."""
    key, base = str(target.get("api_key") or "").strip(), str(target.get("base_url") or "")
    if kind == "openrouter":
        return lambda client: _fetch_openrouter_model_catalog(client, key)
    if kind == "anthropic":
        extra = {"base_url": base} if base and base != ANTHROPIC_BASE_URL else {}
        cache_kw = {"drive_root": drive_root, "use_cache": True} if use_cache else {}
        return lambda client: _fetch_anthropic_model_catalog(
            client, key, record_image_input=record_image_input, **extra, **cache_kw)
    if kind == "gigachat":
        return lambda _client: _fetch_gigachat_model_catalog(
            key, target["scope"], base, target["verify_ssl_certs"], target["user"], target["password"])
    record = {"record_image_input": True} if record_image_input and kind in {"deepseek", "openai-compatible"} else {}
    cache_kw = (
        {
            "drive_root": drive_root,
            "use_cache": use_cache,
            "persist_copilot_snapshot": persist_copilot_snapshot,
            "copilot_snapshot_status": copilot_snapshot_status,
        }
        if (use_cache or persist_copilot_snapshot) and kind == "openai-compatible"
        else {}
    )
    return lambda client: _fetch_openai_compatible_model_catalog(
        client, kind, _CATALOG_LABELS[kind], key, base, **record, **cache_kw)


def _labelled_loader(loader, kind: str, name: str, display: str):
    """Items of a named connection carry its route spelling and label, so the same model
    on two keys stays two entries; built-in items keep their values unless given a custom label."""
    async def load(client):
        items = await loader(client)
        if not name:
            if not display or display == PROVIDER_KINDS[kind].label:
                return items
            return [{**item, "provider_label": display, "source": display,
                     "label": f"{display} · {item['name']}"} for item in items]
        source = connection_id(kind, name)
        return [{**item, "provider_id": source, "provider": source, "provider_label": display, "source": display,
                 "value": f"{source}::{item['id']}", "label": f"{display} · {item['name']}"} for item in items]
    return load


def _provider_specs(
    settings: dict, *, record_image_input: bool = False, drive_root=None, use_cache: bool = False,
    persist_copilot_snapshot: bool = False, copilot_snapshot_status: dict | None = None,
) -> list[tuple[str, Callable[[httpx.AsyncClient], Awaitable[list[dict]]]]]:
    """One catalog read per connection that can serve (built-in and named), keyed by its source id."""
    from ouroboros.llm_attempt import ConnectionUnavailable
    from ouroboros.llm_routing import resolve_target

    rows = connection_rows(settings.get(CONNECTIONS_KEY))
    specs = []
    for route in connection_routes(rows):
        kind, name = route.kind, route.connection
        try:
            target = resolve_target(f"{connection_id(kind, name)}::catalog", settings)
        except ConnectionUnavailable:
            continue
        if target.get("base_url") if kind == "openai-compatible" else connection_configured(route, settings.get, rows):
            specs.append((connection_id(kind, name), _labelled_loader(
                _connection_loader(
                    kind, target, record_image_input, drive_root=drive_root, use_cache=use_cache,
                    persist_copilot_snapshot=persist_copilot_snapshot,
                    copilot_snapshot_status=copilot_snapshot_status,
                ),
                kind, name, connection_display(kind, name, rows))))
    return specs


def _catalog_error_stage(exc: Exception) -> str:
    for cls, stage in ((httpx.TimeoutException, "timeout"), (httpx.ConnectError, "connect"),
                       (httpx.HTTPStatusError, "http"), (httpx.TransportError, "transport"), (ValueError, "parse")):
        if isinstance(exc, cls):
            return stage
    return "error"


async def _load_provider(
    client: httpx.AsyncClient, provider_id: str, loader: Callable[[httpx.AsyncClient], Awaitable[list[dict]]],
) -> tuple[str, list[dict], str, str, int]:
    started = time.perf_counter()
    log.info("model_catalog provider=%s stage=start", provider_id)
    try:
        items = await loader(client)
        duration_ms = int((time.perf_counter() - started) * 1000)
        log.info("model_catalog provider=%s stage=success duration_ms=%s item_count=%s", provider_id, duration_ms, len(items))
        return provider_id, items, "", "", duration_ms
    except Exception as exc:
        duration_ms = int((time.perf_counter() - started) * 1000)
        stage = _catalog_error_stage(exc)
        log.warning("model_catalog provider=%s stage=%s duration_ms=%s error=%s", provider_id, stage, duration_ms, exc)
        return provider_id, [], str(exc), stage, duration_ms


def account_catalog_supported(operations: list[dict], path: str) -> bool:
    """Opt in only when this exact operation declares the accounts query view."""
    return any(
        operation.get("method") == "GET" and operation.get("path") == path
        and any(parameter.get("name") == "view" and parameter.get("location") == "query"
                and "accounts" in (parameter.get("enum") or [])
                for parameter in operation.get("parameters", []) if isinstance(parameter, dict))
        for operation in operations if isinstance(operation, dict)
    )


def account_catalog_models(envelope: dict):
    """Keep each model attached to the account and original catalog that reported it."""
    for account in envelope.get("accounts", []):
        catalog = account.get("catalog")
        if isinstance(catalog, dict):
            for model in catalog.get("models", []):
                if isinstance(model, dict):
                    yield account, catalog, model


def _subscription_model_catalog(source_id: str = "", profile_id: str = "") -> dict:
    """Read raw transport catalogs from the owned engine, never CLI model inventory.

    Account-view engines enumerate every enabled account, retaining independent
    capabilities and failures. Older engines keep selected-account discovery.
    API-only installs do not provision a daemon while browsing model settings.
    """
    from ouroboros.claudexor_daemon import read_owned_gateway, owned_daemon_provisioned

    result = {"items": [], "errors": [], "model_sources": []}
    if not source_id and not owned_daemon_provisioned():
        return result
    try:
        with read_owned_gateway() as gateway:
            try:
                operations = gateway.operations()
            except Exception:
                operations = []  # Discovery compatibility never invents new query support.
            account_view = account_catalog_supported(operations, "/v2/model-sources/:id/models")
            source_view = account_catalog_supported(operations, "/v2/model-sources")
            sources = gateway.list_model_sources(**({"view": "accounts"} if source_view else {})).get("sources", [])
            if account_view:
                result.update(account_catalogs=[], partial=False)
            result["model_sources"] = sources
            for source in sources:
                identifier = str(source.get("id") or "")
                if source_id and identifier != source_id:
                    continue
                try:
                    catalog = gateway.list_source_models(identifier, credential_profile_id=profile_id or None,
                        **({"view": "accounts"} if account_view else {}))
                except Exception as exc:
                    result["errors"].append({"provider_id": "claudexor", "source_id": identifier,
                        "code": str(getattr(exc, "code", "catalog_unavailable")), "error": str(exc)})
                    if account_view:
                        result["partial"] = True
                    continue
                if account_view:
                    result["account_catalogs"].append(catalog)
                    result["partial"] = result["partial"] or catalog.get("partial", False)
                    for account in catalog.get("accounts", []):
                        # A readable account carrying a problem (spent window, cooldown) is account state,
                        # already on its items and account_catalogs; only a missing catalog is a read failure.
                        if account.get("catalog") is None:
                            problem = account.get("problem") or {}
                            result["errors"].append({"provider_id": "claudexor", "source_id": identifier,
                                "credential_profile_id": account.get("credentialProfileId"),
                                "code": problem.get("code", "catalog_unavailable"),
                                "error": problem.get("message", "This account catalog could not be read."),
                                "availability": account.get("availability"), "problem": account.get("problem")})
                    records = account_catalog_models(catalog)
                else:
                    records = ((None, catalog, model) for model in catalog.get("models", []))
                for account, catalog, model in records:
                    model_id = str(model.get("id") or "")
                    if not model_id:
                        continue
                    entry = _build_model_catalog_entry("claudexor", str(source.get("label") or identifier),
                        model_id, str(model.get("label") or model_id), source="Claudexor")
                    entry.update({
                        "source_id": identifier,
                        "value": f"claudexor::{identifier}={model_id}",
                        "credential_profile_id": catalog.get("credentialProfileId"),
                        "account_fingerprint": catalog.get("accountFingerprint"),
                        "context_window": model.get("contextWindow"),
                        "max_context_window": model.get("maxContextWindow"),
                        "max_output_tokens": model.get("maxOutputTokens"),
                        "is_default": model.get("isDefault", False),
                        "supported_options": model.get("supportedOptions", []),
                        "reasoning_efforts": model.get("reasoningEfforts", []),
                        "default_reasoning_effort": model.get("defaultReasoningEffort"),
                        "input_modalities": model.get("inputModalities", []),
                        "provenance": catalog.get("provenance"),
                        "observed_at": catalog.get("observedAt"),
                    })
                    if account is not None:
                        entry.update(availability=account.get("availability"), problem=account.get("problem"),
                                     processing=model.get("processing"))
                    result["items"].append(entry)
            if source_id and not any(str(source.get("id") or "") == source_id for source in sources):
                result["errors"].append({"provider_id": "claudexor", "source_id": source_id,
                    "code": "model_source_unavailable", "error": "This engine does not provide the selected model transport."})
    except Exception as exc:
        result["errors"].append({"provider_id": "claudexor", "source_id": source_id,
            "code": str(getattr(exc, "code", "catalog_unavailable")), "error": str(exc)})
    return result


async def _build_model_catalog_payload(
    request: Request | None, *, settings: dict | None = None, drive_root=None,
    persist_copilot_snapshot: bool = False, copilot_snapshot_status: dict | None = None,
) -> dict:
    subscription = await asyncio.to_thread(_subscription_model_catalog, "", "")
    settings = load_settings() if settings is None else settings
    root = drive_root if drive_root is not None else (request_drive_root(request) if request is not None else DATA_DIR)
    items = list(subscription["items"])
    errors = list(subscription["errors"])
    seen_values: set[str] = set()
    specs = _provider_specs(
        settings, record_image_input=True, drive_root=root, use_cache=True,
        persist_copilot_snapshot=persist_copilot_snapshot,
        copilot_snapshot_status=copilot_snapshot_status,
    )

    timeout = httpx.Timeout(_CATALOG_HTTP_TIMEOUT_SEC)
    try:
        verify = verify_kwargs()
    except ExtraCaBundleError as exc:
        errors.append({"provider_id": "extra_ca_bundle", "error": str(exc), "stage": "trust", "duration_ms": 0})
        results = []
    else:
        async with httpx.AsyncClient(timeout=timeout, **verify) as client:
            results = await asyncio.gather(*[_load_provider(client, pid, loader) for pid, loader in specs])

    decision_models: list[dict] = []
    seen_decisions: set[str] = set()
    for provider_id, provider_items, error, stage, duration_ms in results:
        if error:
            errors.append({"provider_id": provider_id, "error": error, "stage": stage, "duration_ms": duration_ms})
            continue
        for item in provider_items:
            value = str(item.get("value", "") or "")
            decisions = item.get("modality") == "decisions"
            seen = seen_decisions if decisions else seen_values
            if not value or value in seen:
                continue
            seen.add(value)
            (decision_models if decisions else items).append(item)

    for listed in (items, decision_models):
        listed.sort(key=lambda item: (item.get("provider", "").lower(), item.get("name", "").lower()))
    return {**subscription, "items": items, "decision_models": decision_models, "errors": errors}


async def api_model_catalog(_request: Request) -> JSONResponse:
    query = _request.query_params if _request is not None else {}
    source_id = str(query.get("source_id") or "").strip()
    profile_id = str(query.get("credential_profile_id") or "").strip()
    if profile_id and not source_id:
        return json_error("credential_profile_id requires source_id", 400)
    if source_id:
        return JSONResponse(await asyncio.to_thread(_subscription_model_catalog, source_id, profile_id))
    return JSONResponse(await _build_model_catalog_payload(_request))


_INFLIGHT_CATALOG_REFRESHES: dict[tuple[int, str, str, str, bool, bool], asyncio.Task[dict]] = {}


async def _run_model_catalog_refresh(
    drive_root, *, settings: dict, connection: str, model: str, probe_thinking: bool, force_probe: bool,
) -> dict:
    try:
        import ouroboros.foundry_model_catalog as fmc
        summary = await asyncio.to_thread(
            fmc.refresh_foundry_catalog, drive_root, settings=settings,
            connection=connection, model=model, probe_thinking=probe_thinking, force_probe=force_probe,
        )
    except (ImportError, OSError, TimeoutError) as exc:
        summary = {"ok": False, "saved": False, "error": str(exc), "errors": [str(exc)],
                   "probed": 0, "probed_confirmed": 0, "probed_failed": 0}
    copilot_status: dict = {"attempted": False, "saved": True, "stored": 0, "errors": []}
    payload = await _build_model_catalog_payload(
        None, settings=settings, drive_root=drive_root,
        persist_copilot_snapshot=True, copilot_snapshot_status=copilot_status,
    )
    final_summary = dict(summary) if isinstance(summary, dict) else {}
    if copilot_status.get("attempted"):
        final_summary["copilot_saved"] = bool(copilot_status.get("saved", True))
        final_summary["copilot_stored"] = int(copilot_status.get("stored") or 0)
        if not copilot_status.get("saved", True):
            final_summary["saved"] = False
            final_summary["ok"] = False
            existing_errs = list(final_summary.get("errors") or [])
            existing_errs.extend(copilot_status.get("errors") or [])
            final_summary["errors"] = existing_errs
    return {**payload, "refresh_summary": final_summary}


async def api_model_catalog_refresh(request: Request) -> JSONResponse:
    from ouroboros.gateway.widget_assets import _from_parent_page
    if not _from_parent_page(request):
        return json_error("Cross-origin requests are forbidden.", 403, reason_code="cross_origin_forbidden")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return json_error("Expected application/json.", 400, reason_code="invalid_request_body")
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        return json_error("Expected a valid JSON object.", 400, reason_code="invalid_request_body")
    from ouroboros.gateway.management_contracts import ModelCatalogRefreshRequest
    from ouroboros.gateway.schema import validate_ingress
    if schema_errors := validate_ingress(body, ModelCatalogRefreshRequest):
        return json_error(f"invalid request body: {schema_errors[0]}", 400, schema_errors=schema_errors[:8])
    drive_root, settings = request_drive_root(request), load_settings()
    connection, model = str(body.get("connection") or "").strip(), str(body.get("model") or "").strip()
    probe_thinking, force_probe = bool(body.get("probe_thinking", True)), bool(body.get("force_probe", False))
    key = (id(asyncio.get_running_loop()), str(drive_root), connection, model, probe_thinking, force_probe)
    task = _INFLIGHT_CATALOG_REFRESHES.get(key)
    if task is None or task.done():
        task = asyncio.create_task(_run_model_catalog_refresh(
            drive_root, settings=settings, connection=connection, model=model,
            probe_thinking=probe_thinking, force_probe=force_probe,
        ))
        _INFLIGHT_CATALOG_REFRESHES[key] = task

        def _cleanup(done: asyncio.Task[dict], _k=key) -> None:
            if _INFLIGHT_CATALOG_REFRESHES.get(_k) is done:
                _INFLIGHT_CATALOG_REFRESHES.pop(_k, None)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(_cleanup)
    return JSONResponse(await asyncio.shield(task))


async def api_local_model_start(request: Request) -> JSONResponse:
    try:
        body = await request.json()
        source, filename = body.get("source", "").strip(), body.get("filename", "").strip()
        port, n_gpu_layers, n_ctx = int(body.get("port", 8766)), int(body.get("n_gpu_layers", -1)), int(body.get("n_ctx", 0))
        chat_format = body.get("chat_format", "").strip()
        if not source:
            return JSONResponse({"error": "source is required"}, status_code=400)
        from ouroboros.local_model import get_manager, _get_runtime_hint
        mgr = get_manager()
        if mgr.is_running:
            return JSONResponse({"error": "Local model server is already running"}, status_code=409)
        if not await asyncio.to_thread(mgr.check_runtime):
            return JSONResponse({
                "error": "runtime_missing",
                "message": "llama-cpp-python is not installed. Use the 'Install Local Runtime' button to install it first.",
                "hint": _get_runtime_hint(),
            }, status_code=412)
        model_path = await asyncio.to_thread(mgr.download_model, source, filename)
        mgr.start_server(model_path, port=port, n_gpu_layers=n_gpu_layers, n_ctx=n_ctx,
                         chat_format=chat_format, source=source, filename=filename)
        return JSONResponse({"status": "starting", "model_path": model_path})
    except Exception as e:
        return json_exception(e)


async def api_local_model_stop(request: Request) -> JSONResponse:
    try:
        from ouroboros.local_model import get_manager
        get_manager().stop_server()
        return JSONResponse({"status": "stopped"})
    except Exception as e:
        return json_exception(e)


async def api_local_model_status(request: Request) -> JSONResponse:
    try:
        from ouroboros.local_model import get_manager
        mgr = get_manager()
        if mgr._runtime_status == "unknown" and mgr.get_status() == "offline":
            await asyncio.to_thread(mgr.check_runtime)
        return JSONResponse({**mgr.status_dict(), "settings_application": mgr.settings_application(load_settings())})
    except Exception as e:
        return JSONResponse({"status": "error", "error": str(e)})


async def api_local_model_test(request: Request) -> JSONResponse:
    try:
        from ouroboros.local_model import get_manager
        mgr = get_manager()
        if not mgr.is_running:
            return json_error("Local model server is not running", 400)
        return JSONResponse(mgr.test_tool_calling())
    except Exception as e:
        return json_exception(e)


async def api_openai_compatible_models(request: Request) -> JSONResponse:
    """Proxy GET {baseUrl}/models so the onboarding wizard avoids browser CORS limits."""
    try:
        body = await request.json()
        base_url = str(body.get("baseUrl", "") or "").strip()
        api_key = str(body.get("apiKey", "") or "").strip()
        if not base_url:
            return json_error("baseUrl is required", 400)
        async with httpx.AsyncClient(timeout=10.0, **verify_kwargs()) as client:
            models = await _fetch_openai_compatible_model_catalog(
                client, "openai-compatible", "OpenAI-compatible", api_key, base_url, use_cache=False
            )
        model_ids = [parse_model_route(m["value"]).model for m in models
                     if m.get("value") and m.get("modality") != "decisions"]
        return JSONResponse({"models": model_ids})
    except httpx.HTTPStatusError as e:
        return JSONResponse({"error": f"HTTP {e.response.status_code}"}, status_code=502)
    except Exception as e:
        return json_exception(e)


_PROVIDER_TEST_OVERRIDE_KEYS = ALL_PROVIDER_CREDENTIAL_KEYS
_PROVIDER_TEST_KNOWN_IDS: frozenset[str] = frozenset({
    "openrouter", "openai-compatible", *DIRECT_PROVIDER_DEFAULTS,
})


def _uses_custom_catalog_endpoint(provider_id: str, settings: dict, connection: str = "") -> bool:
    if provider_id == "openai-compatible":
        return True
    if provider_id != "anthropic":
        return False
    from ouroboros.llm_attempt import ConnectionUnavailable
    from ouroboros.llm_routing import resolve_target

    try:
        target = resolve_target(f"{connection_id(provider_id, connection)}::catalog", settings)
    except ConnectionUnavailable:
        return False
    return str(target.get("base_url") or "").rstrip("/") != ANTHROPIC_BASE_URL


def _provider_test_model(provider_id: str, settings: dict, connection: str = "") -> str:
    """One deterministic runtime/default model of the kind, without catalog I/O, spelled
    on the connection under test (``connection`` '' = the built-in one). A route on that
    connection wins; a fixed provider serves the same ids on every key, while a custom
    endpoint (compatible or custom-base Anthropic) discovers models from its own catalog."""
    routes = [route for key in ACTIVE_MODEL_SETTING_KEYS
              for route in map(parse_model_route, str(settings.get(key, "") or "").split(","))
              if route.kind == provider_id and route.valid and route.model.strip()]
    own = [route for route in routes if route.connection == connection]
    custom_endpoint = _uses_custom_catalog_endpoint(provider_id, settings, connection)
    shared = [] if custom_endpoint else routes
    native = next((route.model.strip() for route in own or shared), "")
    if not native and not custom_endpoint:
        default = (OPENROUTER_DEFAULTS if provider_id == "openrouter" else DIRECT_PROVIDER_DEFAULTS.get(provider_id) or {})
        native = parse_model_route(str(default.get("main") or "").strip()).model.strip()
    if not native or (provider_id == "openrouter" and not connection):
        return native
    return f"{connection_id(provider_id, connection)}::{native}"


_NON_CHAT_PROBE_TOKENS = ("dall-e", "gpt-image", "tts", "whisper", "embedding", "rerank", "moderation", "sora")


def _is_likely_non_chat_probe_model(model_id: str) -> bool:
    lowered = model_id.strip().lower()
    return any(token in lowered for token in _NON_CHAT_PROBE_TOKENS)


_CATALOG_AUTH_ONLY = "\x00catalog_auth_only"
_CATALOG_NO_CHAT_MODEL = "\x00catalog_no_chat_model"


def _catalog_read_verifies_auth(source_id: str, settings: dict) -> bool:
    route = parse_model_route(f"{source_id}::")
    if route.kind == "anthropic":
        return True
    if route.kind != "openai-compatible":
        return False
    from ouroboros.llm_attempt import ConnectionUnavailable
    from ouroboros.llm_routing import resolve_target
    try:
        target = resolve_target(f"{source_id}::catalog", settings)
    except ConnectionUnavailable:
        return False
    return bool(_azure_foundry_origin(str(target.get("base_url") or ""), expected_suffix="/openai/v1")
                or not str(target.get("api_key") or "").strip())


def _discover_provider_test_model(source_id: str, settings: dict) -> str:
    """Catalog discovery for custom endpoints; falls back on 404 for custom Anthropic proxies."""
    kind = parse_model_route(f"{source_id}::").kind
    if kind not in {"openai-compatible", "anthropic"}:
        return ""

    async def load_first() -> str:
        loader = dict(_provider_specs(settings)).get(source_id)
        if loader is None:
            return ""
        async with httpx.AsyncClient(timeout=httpx.Timeout(_CATALOG_HTTP_TIMEOUT_SEC), **verify_kwargs()) as client:
            try:
                items = await loader(client)
            except httpx.HTTPStatusError as exc:
                if kind == "anthropic" and getattr(exc.response, "status_code", None) == 404:
                    return f"{source_id}::{parse_model_route(str(DIRECT_PROVIDER_DEFAULTS['anthropic']['main'])).model.strip()}"
                raise
        chat_items = [item for item in items if item.get("modality") != "decisions"
                      and not _is_likely_non_chat_probe_model(str(item.get("id") or ""))]
        if chat_items:
            return str(chat_items[0].get("value") or "").strip()
        return _CATALOG_AUTH_ONLY if _catalog_read_verifies_auth(source_id, settings) else _CATALOG_NO_CHAT_MODEL

    return asyncio.run(load_first())


def _provider_test_log(provider_id: str, model: str, result: dict, duration_ms: int) -> None:
    facts = redact_projection({
        "provider_id": provider_id,
        "model": model,
        "ok": bool(result.get("ok")),
        "error_category": str(result.get("error") or ""),
        "status_code": result.get("status_code"),
        "exception_type": str(result.get("exception_type") or ""),
        "duration_ms": duration_ms,
    }).value
    logger = log.info if facts.get("ok") else log.warning
    logger("provider_test result=%s", facts)


def _run_provider_test_with_settings(provider_id: str, settings: dict, connection: str = "") -> dict:
    """Run selection, optional discovery, client construction and one send."""
    from ouroboros.llm import LLMClient
    from ouroboros.llm_probe import controlled_probe_error

    started = time.perf_counter()
    model = ""
    try:
        model = _provider_test_model(provider_id, settings, connection)
        if not model:
            model = _discover_provider_test_model(connection_id(provider_id, connection), settings)
        if model == _CATALOG_AUTH_ONLY:
            model, result = "", {"ok": True, "status_code": 200, "exception_type": ""}
        elif model == _CATALOG_NO_CHAT_MODEL:
            model, result = "", {"ok": False, "error": "Model unavailable", "status_code": 404, "exception_type": "ModelUnavailable"}
        elif not model:
            result = {"ok": False, "error": "Provider is not configured", "status_code": None, "exception_type": "ProviderNotConfigured"}
        else:
            result = LLMClient().probe_provider_readiness(model, settings=settings)
    except Exception as exc:
        result = controlled_probe_error(exc)
    duration_ms = int((time.perf_counter() - started) * 1000)
    _provider_test_log(provider_id, model or ("(catalog-auth)" if result.get("ok") else ""), result, duration_ms)
    public = {"ok": bool(result.get("ok"))}
    if not public["ok"]:
        public["error"] = str(result.get("error") or "Model request failed")
    return public


def _run_provider_test(provider_id: str, overrides: dict[str, str], connection: str = "") -> dict:
    """Load and merge the request-local draft inside the worker thread.

    Test is the owner's explicit request, so a switched-off connection is tested too.
    A named connection's draft fields override its saved row (a row not saved yet is
    tested from the draft alone); an unchanged secret's placeholder keeps the saved one."""
    from ouroboros.secret_masking import looks_masked_settings_secret

    settings = dict(load_settings())
    saved_rows = connection_rows(settings.get(CONNECTIONS_KEY))
    under_test = (provider_id, connection or BUILTIN_CONNECTION)
    rows = [row for row in saved_rows if (row.get("kind"), row.get("name")) != under_test]
    if connection:
        secrets = {field: flat for field, flat, secret in PROVIDER_KINDS[provider_id].fields if secret}
        draft = {key: value.strip() for key, value in overrides.items()
                 if not (key in secrets and looks_masked_settings_secret(secrets[key], value))}
        row = {**(find_row(saved_rows, provider_id, connection) or {"kind": provider_id, "name": connection}),
               **draft, "enabled": True}
        rows.append(row)
        read = row.get
    else:
        settings = _builtin_test_settings(provider_id, settings, overrides)
        read = lambda field: settings.get(PROVIDER_KINDS[provider_id].flat_key(field))  # noqa: E731
    problem = next((field for field in ("region", "plan") if choice_error(provider_id, field, read(field))), "")
    if problem:
        return {"error": {"region": "unknown MiniMax region", "plan": "unknown Z.ai plan"}[problem], "_http_status": 400}
    settings[CONNECTIONS_KEY] = rows
    return _run_provider_test_with_settings(provider_id, settings, *((connection,) if connection else ()))


def _builtin_test_settings(provider_id: str, settings: dict, overrides: dict[str, str]) -> dict:
    """The built-in connection's draft: flat-key overrides over the saved settings."""
    if provider_id == "openai-compatible":
        # No-edit requests retain the historical OPENAI_* fallback. An explicit
        # Clear on the dedicated card must not silently restore the corresponding
        # legacy value for this request-local probe.
        legacy_fallbacks = COMPATIBLE_LEGACY_PAIR
        if not any(str(settings.get(key, "") or "").strip() for key in legacy_fallbacks):
            # A legacy install has no dedicated compatible pair yet. Preserve the
            # saved half the owner did not edit while the other half is a draft.
            for dedicated_key, legacy_key in legacy_fallbacks.items():
                if dedicated_key not in overrides:
                    settings[dedicated_key] = str(settings.get(legacy_key, "") or "").strip()
        for dedicated_key, legacy_key in legacy_fallbacks.items():
            if dedicated_key in overrides and not overrides[dedicated_key].strip():
                settings[legacy_key] = ""
    settings.update({key: value.strip() for key, value in overrides.items()})
    return settings


async def api_provider_test(request: Request) -> JSONResponse:
    """Run one request-local, physically accounted completion probe."""
    try:
        body = await request.json()
    except Exception:
        return json_error("request body must be a JSON object", 400)
    if not isinstance(body, dict):
        return json_error("request body must be a JSON object", 400)
    # Executable gateway ABI (ABI-3, Q7=A): ProviderTestRequest schema gate.
    from ouroboros.gateway.contracts import ProviderTestRequest
    from ouroboros.gateway.schema import validate_ingress

    schema_errors = validate_ingress(body, ProviderTestRequest)
    if schema_errors:
        return json_error(
            f"invalid request body: {schema_errors[0]}", 400,
            schema_errors=schema_errors[:8],
        )
    provider_id = str(body.get("provider_id", "") or "").strip()
    if not provider_id:
        return json_error("provider_id is required", 400)
    if provider_id not in _PROVIDER_TEST_KNOWN_IDS:
        return json_error("unknown provider id", 400)
    # A named connection is tested with its row's draft fields; the built-in one with flat keys.
    connection = str(body.get("connection") or "").strip()
    connection = "" if connection == BUILTIN_CONNECTION else connection
    if connection and not parse_model_route(f"{provider_id}@{connection}::").valid:
        return json_error("connection must be a name of 1-32 lowercase letters, digits, '-' or '_'", 400)

    overrides = body.get("overrides")
    if overrides is None:
        overrides = {}
    if not isinstance(overrides, dict):
        return json_error("overrides must be an object", 400)
    allowed = ({field for field, _flat, _secret in PROVIDER_KINDS[provider_id].fields} if connection
               else _PROVIDER_TEST_OVERRIDE_KEYS)
    unknown = sorted(str(key) for key in overrides if str(key) not in allowed)
    if unknown:
        return json_error(f"unsupported override keys: {', '.join(unknown)}", 400)
    if any(not isinstance(value, str) for value in overrides.values()):
        return json_error("override values must be strings", 400)

    result = await asyncio.to_thread(
        _run_provider_test,
        provider_id,
        {str(key): value for key, value in overrides.items()},
        *((connection,) if connection else ()),
    )
    status_code = int(result.pop("_http_status", 200))
    return JSONResponse(result, status_code=status_code)


async def api_local_model_install_runtime(request: Request) -> JSONResponse:
    """Start an async install of llama-cpp-python; callers poll ``/api/local-model/status``."""
    try:
        from ouroboros.local_model import get_manager
        mgr = get_manager()
        if mgr._runtime_status == "installing":
            return JSONResponse({"status": "already_installing"})
        mgr.install_runtime()
        return JSONResponse({"status": "installing"})
    except Exception as e:
        return json_exception(e)
