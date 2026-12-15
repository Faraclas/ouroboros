"""Durable on-demand Azure AI Foundry model catalog and cached route capabilities.

Strict on-demand rule:
- Confirmed entries in ``state/capability_evidence.json`` under ``"foundry_catalog"``
  have NO TTL expiry and NO background refresh. When a catalog entry exists for
  ``(origin, deployment_id)``, callers read it with zero network I/O.
- Only ``refresh_foundry_catalog`` re-lists live deployments, prunes removed ones,
  refreshes Microsoft Foundry Model Registry limits, and runs empirical thinking
  probes (preserving prior ``ok`` probes for unchanged ``(id, model_name, model_version)``
  unless ``force_probe=True``).
- ``ensure_foundry_model_cataloged`` lazily discovers a single uncataloged deployment
  under a per-``(origin, deployment_id)`` single-flight lock.
- Transient probe errors carry a 30-minute cooldown and never claim an effort level
  is unsupported or erase prior confirmed limits/probes.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

from ouroboros.decision_models import (
    AZURE_DEPLOYMENTS_API_VERSION,
    azure_foundry_origin,
    foundry_decision_protocol,
)
from ouroboros.provider_models import connection_id, parse_model_route
from ouroboros.utils import utc_now_iso

log = logging.getLogger(__name__)

FOUNDRY_DEPLOYMENTS_V1_PATH = "/api/projects/_default/deployments?api-version=v1"
FOUNDRY_REGISTRY_URL_TEMPLATE = "https://ai.azure.com/api/{region}/modelregistry/v1.0/registry/models"
_PROBE_TRANSIENT_COOLDOWN_SEC = 30 * 60.0

_NON_CHAT_TOKENS = (
    "embedding", "embed-", "text-embedding", "whisper", "tts", "dall-e",
    "gpt-image", "flux", "sora", "moderation", "audio", "realtime", "rerank",
)
_CHAT_TASK_MARKERS = ("chat", "responses", "messages")
_CTX_KEYS = ("textContextWindow", "max_context_length", "contextWindow", "context_window",
             "maxContextWindow", "max_context_window_tokens")
_INPUT_KEYS = ("maxInputTokens", "max_input_tokens", "maxPromptTokens", "max_prompt_tokens")
_OUTPUT_KEYS = ("maxOutputTokens", "max_output_tokens", "maxCompletionTokens", "max_completion_tokens")
_LIMIT_FIELDS = ("registry", "context_window", "max_input_tokens", "max_output_tokens",
                 "inference_tasks", "input_modalities", "limits_source", "limits_observed_at")

_LOCK_GUARD = threading.Lock()
_FLIGHT_LOCKS: dict[Any, threading.Lock] = {}


def _flight_lock(key: Any) -> threading.Lock:
    with _LOCK_GUARD:
        lock = _FLIGHT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _FLIGHT_LOCKS[key] = lock
        return lock


def _normalize_origin(raw: str) -> str:
    found = azure_foundry_origin(raw)
    if found:
        return found.lower()
    parts = urlsplit(str(raw or "").strip())
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}" if parts.scheme in {"http", "https"} and parts.netloc else ""


def _normalize_region(raw: str) -> str:
    return re.sub(r"[\s\-_]+", "", str(raw or "").strip().lower())


def _parse_positive_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value if value > 0 else 0
    if isinstance(value, float):
        return int(value) if value > 0 and value.is_integer() else 0
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "").replace("_", "")
        try:
            num = int(cleaned) if cleaned else 0
            return num if num > 0 else 0
        except ValueError:
            return 0
    return 0


def _parse_inference_tasks(value: Any) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            value = json.loads(text)
        except ValueError:
            value = [part.strip() for part in text.split(",") if part.strip()]
    items = list(value.keys()) if isinstance(value, dict) else (list(value) if isinstance(value, (list, tuple, set)) else [])
    seen: list[str] = []
    for item in items:
        s = str(item or "").strip().lower()
        if s and s not in seen:
            seen.append(s)
    return seen


def _infer_publisher(model_name: str) -> str:
    low = str(model_name or "").strip().lower()
    if low.startswith(("gpt", "o1", "o3", "o4", "codex", "davinci", "text-embedding", "whisper", "tts", "dall-e")):
        return "OpenAI"
    if "claude" in low or "anthropic" in low:
        return "Anthropic"
    if low.startswith(("microsoft-", "phi-", "mai-")):
        return "Microsoft"
    return ""


def _foundry_registry_name(publisher: str, model_name: str) -> str:
    pub = str(publisher or "").strip().lower()
    low = str(model_name or "").strip().lower()
    if "openai" in pub or low.startswith(("gpt", "o1", "o3", "o4")):
        return "azure-openai"
    if "anthropic" in pub or "claude" in low:
        return "azureml-anthropic"
    if "microsoft" in pub:
        return "azureml"
    return ""


def _is_anthropic_deployment(dep: Mapping[str, Any]) -> bool:
    pub = str(dep.get("publisher") or "").strip().lower()
    name = str(dep.get("model_name") or dep.get("id") or "").strip().lower()
    return "anthropic" in pub or name.startswith("claude") or "anthropic" in name


def _is_chat_probeable_deployment(dep: Mapping[str, Any]) -> bool:
    model_name = str(dep.get("model_name") or dep.get("id") or "").strip().lower()
    dep_id = str(dep.get("id") or "").strip().lower()
    if not dep_id or "decision" in model_name or foundry_decision_protocol(model_name) == "systemone":
        return False
    if any(tok in model_name or tok in dep_id for tok in _NON_CHAT_TOKENS):
        return False
    tasks = dep.get("inference_tasks") or []
    if isinstance(tasks, list) and tasks:
        if not any(any(marker in str(t).lower() for marker in _CHAT_TASK_MARKERS) for t in tasks):
            return False
    caps = dep.get("capabilities")
    if isinstance(caps, dict):
        if caps.get("embeddings") is True or str(caps.get("embeddings")).strip().lower() == "true":
            return False
        chat_false = caps.get("chat_completion") is False or str(caps.get("chat_completion")).strip().lower() == "false"
        if chat_false and not any(t in {"messages", "responses"} for t in (tasks or [])):
            return False
    return True


def _bare_deployment_id(model: str) -> str:
    text = str(model or "").strip()
    return (parse_model_route(text).model.strip() or text) if text else ""


# --- Pure disk readers (ZERO network I/O) -------------------------------------


def _read_store(drive_root: Any, evidence_data: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
    if isinstance(evidence_data, Mapping):
        return evidence_data
    from ouroboros.capability_evidence import _read
    return _read(drive_root)


def read_cached_foundry_catalog(
    drive_root: Any, origin: str, *, evidence_data: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return the cached catalog dict for ``origin`` from disk, or None. Pure disk read."""
    origin_key = _normalize_origin(origin)
    catalogs = _read_store(drive_root, evidence_data).get("foundry_catalog") if origin_key else None
    entry = catalogs.get(origin_key) if isinstance(catalogs, dict) else None
    return dict(entry) if isinstance(entry, dict) else None


def read_cached_foundry_deployment(
    drive_root: Any, origin: str, deployment_id: str, *, evidence_data: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return one cached deployment dict for ``(origin, deployment_id)``, or None. Pure disk read."""
    catalog = read_cached_foundry_catalog(drive_root, origin, evidence_data=evidence_data)
    deployments = catalog.get("deployments") if isinstance(catalog, dict) else None
    dep_key = str(deployment_id or "").strip()
    entry = deployments.get(dep_key) if isinstance(deployments, dict) and dep_key else None
    return dict(entry) if isinstance(entry, dict) else None


def _capabilities_from_foundry_deployment(dep: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("context_window", "max_input_tokens", "max_output_tokens"):
        val = _parse_positive_int(dep.get(key))
        if val:
            out[key] = val
    efforts: list[str] = []
    off_known = False
    off_supported = False
    raw_efforts = dep.get("reasoning_efforts")
    probe = dep.get("thinking_probe") if isinstance(dep.get("thinking_probe"), dict) else {}
    if isinstance(raw_efforts, list) and raw_efforts:
        efforts = [str(e) for e in raw_efforts if isinstance(e, str) and e]
        off_known, off_supported = True, bool(dep.get("reasoning_off_supported", "none" in efforts))
    elif probe.get("status") == "ok" and isinstance(probe.get("reasoning_efforts"), list):
        efforts = [str(e) for e in probe["reasoning_efforts"] if isinstance(e, str) and e]
        off_known, off_supported = True, bool(probe.get("reasoning_off_supported", "none" in efforts))
    if efforts or off_known:
        out["reasoning_efforts"] = efforts
        out["reasoning_off_supported"] = off_supported
    if out:
        source = str(dep.get("limits_source") or "").strip()
        out["capability_source"] = source or ("azure_foundry_probe" if (efforts or off_known) else "azure_foundry_catalog")
    return out


def _cached_response_limit_tokens(
    data: Mapping[str, Any], *, provider: str, model: str, base_url: str,
    options: dict[str, Any] | None, scope: str = "",
) -> tuple[int, str]:
    from ouroboros import capability_evidence as ce
    from ouroboros.response_limits import _response_fingerprint, positive_limit

    fp = _response_fingerprint(provider=provider, model=model, base_url=base_url, options=options)
    ack = (data.get("response_acks") or {}).get(fp)
    if isinstance(ack, dict) and positive_limit(ack.get("max_output_tokens")):
        return int(ack["max_output_tokens"]), str(ack.get("source") or "owner_ack")
    cache_key = f"{fp}:{scope}" if scope else fp
    cached = (data.get("response_limits") or {}).get(cache_key)
    if not isinstance(cached, dict) or (scope and cached.get("metadata_scope") != scope):
        return 0, ""
    max_out = positive_limit(cached.get("max_output_tokens"))
    if not max_out or ce._age_seconds(str(cached.get("observed_at") or "")) > ce._CONFIRMED_TTL_SEC:
        return 0, ""
    return max_out, str(cached.get("source") or ce.SOURCE_PROVIDER_METADATA)


def read_cached_route_capabilities(
    drive_root: Any,
    *,
    provider: str,
    model: str,
    base_url: str = "",
    api_key: str = "",
    options: dict[str, Any] | None = None,
    evidence_data: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Pure disk read of cached capabilities for any route. ZERO network I/O."""
    from ouroboros import capability_evidence as ce
    from ouroboros.copilot_model_limits import metadata_scope
    from ouroboros.copilot_responses import copilot_endpoint
    from ouroboros.response_limits import positive_limit

    prov = str(provider or "").strip().lower()
    origin = azure_foundry_origin(base_url) if base_url else ""
    data = _read_store(drive_root, evidence_data)

    if origin and prov in {"openai-compatible", "anthropic"}:
        dep = read_cached_foundry_deployment(drive_root, origin, _bare_deployment_id(model), evidence_data=data)
        return _capabilities_from_foundry_deployment(dep) if dep else {}

    if prov == "openai-compatible" and copilot_endpoint(base_url):
        scope = metadata_scope(base_url, api_key) if api_key else ""
        if not scope:
            return {}
        probes = data.get("probes") or {}
        fp = ce.route_fingerprint(provider=prov, model=model, base_url=base_url, options=options)
        row = ce._copilot_cached_row(probes, fp, scope)
        if not row:
            parsed = parse_model_route(model)
            if parsed.valid and parsed.connection and parsed.model:
                canon_model = f"{prov}::{parsed.model}"
                canon_fp = ce.route_fingerprint(provider=prov, model=canon_model, base_url=base_url, options=options)
                row = ce._copilot_cached_row(probes, canon_fp, scope)
                if row:
                    fp = canon_fp
        ev = (
            ce._cached_evidence(row, fp, model, prov)
            if row.get("status") == ce.STATUS_CONFIRMED and ce._age_seconds(str(row.get("ts") or "")) <= ce._CONFIRMED_TTL_SEC
            else None
        )
        out: dict[str, Any] = {}
        if ev is not None:
            for item in ev.declared_limits or ():
                if item.get("kind") == "total" and positive_limit(item.get("tokens")):
                    out["context_window"] = int(item["tokens"])
                elif item.get("kind") == "input" and positive_limit(item.get("tokens")):
                    out["max_input_tokens"] = int(item["tokens"])
            if "context_window" not in out and ev.window_tokens > 0 and ev.window_kind == "total":
                out["context_window"] = int(ev.window_tokens)
            if "max_input_tokens" not in out and ev.window_tokens > 0 and ev.window_kind == "input":
                out["max_input_tokens"] = int(ev.window_tokens)
            if ev.pricing_tiers:
                out["pricing_tiers"] = dict(ev.pricing_tiers)
            details = ev.catalog_details or {}
            if isinstance(details.get("reasoning_efforts"), list) and details["reasoning_efforts"]:
                out["reasoning_efforts"] = list(details["reasoning_efforts"])
                out["reasoning_off_supported"] = bool(
                    details.get("reasoning_off_supported", "none" in details["reasoning_efforts"])
                )
        max_out, _rl_src = _cached_response_limit_tokens(
            data, provider=prov, model=model, base_url=base_url, options=options, scope=scope,
        )
        if max_out > 0:
            out["max_output_tokens"] = max_out
        if out:
            out["capability_source"] = "copilot_catalog"
        return out

    fp = ce.route_fingerprint(provider=prov, base_url=base_url, model=model, options=options)
    out, source = {}, ""
    ack = (data.get("owner_acks") or {}).get(fp)
    if isinstance(ack, dict) and not ce.retired_owner_ack(ack) and positive_limit(ack.get("window_tokens")):
        out["context_window"], source = int(ack["window_tokens"]), ce.SOURCE_OWNER_ACK
    else:
        row = (data.get("probes") or {}).get(fp)
        if (isinstance(row, dict) and row.get("status") == ce.STATUS_CONFIRMED
                and ce._age_seconds(str(row.get("ts") or "")) <= ce._CONFIRMED_TTL_SEC
                and positive_limit(row.get("window_tokens"))):
            key = "max_input_tokens" if str(row.get("window_kind") or "total") == "input" else "context_window"
            out[key] = int(row["window_tokens"])
            source = str(row.get("source") or ce.SOURCE_PROVIDER_METADATA)
    max_out, rl_source = _cached_response_limit_tokens(
        data, provider=prov, model=model, base_url=base_url, options=options,
    )
    if max_out > 0:
        out["max_output_tokens"] = max_out
        source = source or rl_source
    if out:
        out["capability_source"] = source or "provider_metadata"
    return out


# --- Evidence bridge helpers (capability_evidence & response_limits) ----------


def _resolve_foundry_deployment(
    drive_root: Any, *, provider: str, model: str, base_url: str, allow_fetch: bool = False, api_key: Optional[str] = None,
) -> tuple[str, dict[str, Any] | None]:
    """Strictly passive disk lookup; never triggers network discovery from generic allow_fetch."""
    origin = azure_foundry_origin(base_url)
    if not origin:
        return "", None
    return origin, read_cached_foundry_deployment(drive_root, origin, _bare_deployment_id(model))


def foundry_window_evidence(
    drive_root: Any, *, provider: str, model: str, base_url: str, fp: str,
    allow_fetch: bool, api_key: Optional[str] = None,
):
    """Return confirmed CapabilityEvidence for a Foundry route from foundry_catalog, or None."""
    from ouroboros.capability_evidence import CapabilityEvidence, SOURCE_PROVIDER_METADATA, STATUS_CONFIRMED

    origin, dep = _resolve_foundry_deployment(
        drive_root, provider=provider, model=model, base_url=base_url, allow_fetch=allow_fetch, api_key=api_key,
    )
    if not dep:
        return None
    ctx, max_in = _parse_positive_int(dep.get("context_window")), _parse_positive_int(dep.get("max_input_tokens"))
    window = ctx or max_in
    if not window:
        return None
    catalog = read_cached_foundry_catalog(drive_root, origin) or {}
    observed_at = str(dep.get("limits_observed_at") or catalog.get("refreshed_at") or "")
    declared = ([{"kind": "input", "tokens": max_in}] if max_in else []) + ([{"kind": "total", "tokens": ctx}] if ctx else [])
    model_name, model_version = str(dep.get("model_name") or _bare_deployment_id(model)), str(dep.get("model_version") or "")
    label = " ".join(part for part in (model_name, model_version) if part)
    details: dict[str, Any] = {
        "source": "azure_foundry_registry", "model_name": model_name, "model_version": model_version,
        "registry": str(dep.get("registry") or ""), "region": str(dep.get("region") or catalog.get("region") or ""),
    }
    if isinstance(dep.get("reasoning_efforts"), list) and dep["reasoning_efforts"]:
        details["reasoning_efforts"] = list(dep["reasoning_efforts"])
        details["reasoning_off_supported"] = bool(dep.get("reasoning_off_supported", "none" in dep["reasoning_efforts"]))
    return CapabilityEvidence(
        window_tokens=window, status=STATUS_CONFIRMED, source=SOURCE_PROVIDER_METADATA, route_fp=fp,
        model=model, provider=provider, ts=observed_at, stale=False, window_kind="total" if ctx else "input",
        detail=f"Azure Foundry Model Registry ({label})" if label else "Azure Foundry Model Registry",
        declared_limits=declared, catalog_details=details,
    )


def foundry_response_limit(
    drive_root: Any, *, provider: str, model: str, base_url: str, fp: str,
    allow_fetch: bool, api_key: Optional[str] = None,
):
    """Return confirmed ResponseLimit for a Foundry route from foundry_catalog, or None."""
    from ouroboros.response_limits import ResponseLimit

    origin, dep = _resolve_foundry_deployment(
        drive_root, provider=provider, model=model, base_url=base_url, allow_fetch=allow_fetch, api_key=api_key,
    )
    max_out = _parse_positive_int((dep or {}).get("max_output_tokens"))
    if not max_out:
        return None
    catalog = read_cached_foundry_catalog(drive_root, origin) or {}
    observed_at = str(dep.get("limits_observed_at") or catalog.get("refreshed_at") or "")
    return ResponseLimit(
        max_output_tokens=max_out, status="confirmed", source="Azure Foundry Model Registry",
        observed_at=observed_at, stale=False, route_fp=fp,
    )


# --- Remote discovery (GA v1 deployments + preview fallback + Registry) -------


def _parse_deployments(body: Any, *, api_source: str) -> list[dict[str, Any]] | None:
    if not isinstance(body, dict):
        return None
    keys = ("value", "data") if api_source == "foundry_v1" else ("data", "value")
    raw = next((body.get(k) for k in keys if isinstance(body.get(k), list)), None)
    if raw is None:
        return None
    allowed_status = {"", "succeeded", "active"} if api_source == "foundry_v1" else {"", "succeeded"}
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        dep_id = str((item.get("name") or item.get("id")) if api_source == "foundry_v1" else (item.get("id") or item.get("name")) or "").strip()
        if not dep_id or str(item.get("status") or "").strip().lower() not in allowed_status:
            continue
        model_name = str((item.get("modelName") or item.get("model")) if api_source == "foundry_v1" else (item.get("model") or item.get("modelName")) or dep_id).strip()
        out.append({
            "id": dep_id,
            "model_name": model_name,
            "model_version": str(item.get("modelVersion") or "").strip(),
            "publisher": str(item.get("modelPublisher") or _infer_publisher(model_name)).strip(),
            "sku": item.get("sku"),
            "capabilities": dict(item["capabilities"]) if isinstance(item.get("capabilities"), dict) else {},
            "api_source": api_source,
        })
    return out


def fetch_foundry_deployments(
    origin: str, api_key: str, *, client: Any = None, timeout: float = 20.0,
) -> tuple[list[dict[str, Any]] | None, str]:
    """List deployments via GA v1 API, falling back to 2023-03-15-preview on 404/405/501.

    Never swallows 401/403 authentication/authorization failures.
    """
    import httpx
    from ouroboros.net_transport import verify_kwargs

    origin_root = _normalize_origin(origin)
    if not origin_root:
        return None, ""
    headers = {"api-key": str(api_key)} if str(api_key or "").strip() else {}
    owns_client = client is None
    http = httpx.Client(timeout=float(timeout), **verify_kwargs()) if owns_client else client
    try:
        resp = http.get(f"{origin_root}{FOUNDRY_DEPLOYMENTS_V1_PATH}", headers=headers)
        region = _normalize_region(resp.headers.get("x-ms-region") or "")
        if resp.status_code in {401, 403}:
            resp.raise_for_status()
        if resp.status_code == 200:
            return _parse_deployments(resp.json(), api_source="foundry_v1"), region
        if resp.status_code in {404, 405, 501}:
            resp2 = http.get(f"{origin_root}/openai/deployments?api-version={AZURE_DEPLOYMENTS_API_VERSION}", headers=headers)
            region = region or _normalize_region(resp2.headers.get("x-ms-region") or "")
            if resp2.status_code in {401, 403}:
                resp2.raise_for_status()
            if resp2.status_code == 404:
                return None, region
            resp2.raise_for_status()
            return _parse_deployments(resp2.json(), api_source="azure_preview_2023_03_15"), region
        resp.raise_for_status()
        return None, region
    finally:
        if owns_client:
            http.close()


def _registry_property_maps(payload: Any) -> list[dict[str, Any]]:
    item: Any = payload
    if isinstance(item, list):
        item = next((el for el in item if isinstance(el, dict)), None)
    elif isinstance(item, dict):
        for list_key in ("value", "models", "data"):
            nested = item.get(list_key)
            if isinstance(nested, list):
                first = next((el for el in nested if isinstance(el, dict)), None)
                if first is not None:
                    item = first
                    break
    if not isinstance(item, dict):
        return []
    maps: list[dict[str, Any]] = []
    for key in ("systemMetadata", "properties", "kvTags", "modelMetadata", "capabilities", "limits", "systemData"):
        sub = item.get(key)
        if isinstance(sub, dict):
            maps.append(sub)
            for nested_key in ("tasks", "properties"):
                if isinstance(sub.get(nested_key), dict):
                    maps.append(sub[nested_key])
    maps.append(item)
    return maps


def fetch_foundry_registry_limits(
    region: str, publisher: str, model_name: str, model_version: str,
    *, client: Any = None, timeout: float = 10.0,
) -> dict[str, Any] | None:
    """Query unauthenticated Microsoft Foundry Model Registry for context/output limits."""
    import httpx
    from ouroboros.net_transport import verify_kwargs

    norm_region, name, version = _normalize_region(region), str(model_name or "").strip(), str(model_version or "").strip()
    registry = _foundry_registry_name(publisher, name)
    if not norm_region or not registry or not name:
        return None
    asset_ref = (
        f"azureml://registries/{registry}/models/{name}/versions/{version}"
        if version else f"azureml://registries/{registry}/models/{name}"
    )
    owns_client = client is None
    http = httpx.Client(timeout=float(timeout), **verify_kwargs()) if owns_client else client
    try:
        resp = http.get(FOUNDRY_REGISTRY_URL_TEMPLATE.format(region=norm_region), params={"assetIdOrReference": asset_ref})
        if resp.status_code != 200:
            return None
        payload = resp.json()
    except Exception:
        log.debug("foundry registry lookup failed for %s/%s@%s", registry, name, version, exc_info=True)
        return None
    finally:
        if owns_client:
            http.close()

    maps = _registry_property_maps(payload)
    if not maps:
        return None
    first_int = lambda keys: next((v for m in maps for k in keys if (v := _parse_positive_int(m.get(k))) > 0), 0)
    context_window, max_input, max_output = first_int(_CTX_KEYS), first_int(_INPUT_KEYS), first_int(_OUTPUT_KEYS)
    inference_tasks = next(
        (t for m in maps for k in ("inferenceTasks", "inference_tasks", "task") if m.get(k) is not None and (t := _parse_inference_tasks(m[k]))),
        [],
    )
    input_modalities = next(
        (t for m in maps for k in ("inputModalities", "input_modalities", "modalities") if m.get(k) is not None and (t := _parse_inference_tasks(m[k]))),
        [],
    )
    if not (context_window or max_input or max_output or inference_tasks or input_modalities):
        return None
    out = {
        "registry": registry, "region": norm_region, "model_name": name, "model_version": version,
        "context_window": context_window, "max_input_tokens": max_input, "max_output_tokens": max_output,
        "inference_tasks": inference_tasks, "source": "azure_foundry_registry",
    }
    if input_modalities:
        out["input_modalities"] = input_modalities
    return out


# --- Merge & persistence helpers ----------------------------------------------


def _same_deployment_identity(prior: Mapping[str, Any] | None, current: Mapping[str, Any]) -> bool:
    if not isinstance(prior, Mapping):
        return False
    return all(str(prior.get(k) or "") == str(current.get(k) or "") for k in ("id", "model_name", "model_version"))


def _probe_in_transient_cooldown(prior: Mapping[str, Any] | None) -> bool:
    from ouroboros.capability_evidence import _age_seconds

    probe = prior.get("thinking_probe") if isinstance(prior, Mapping) else None
    return isinstance(probe, Mapping) and probe.get("status") == "transient_error" and (
        _age_seconds(str(probe.get("probed_at") or "")) < _PROBE_TRANSIENT_COOLDOWN_SEC
    )


def _run_thinking_probe(
    model: str, *, settings: Mapping[str, Any], inference_tasks: tuple[str, ...] | list[str] = (),
    timeout: float = 20.0, inherit_usage_scope: bool = False,
) -> dict[str, Any]:
    from ouroboros.llm_probe import probe_thinking_capabilities
    from ouroboros.llm_routing import resolve_target

    try:
        target = resolve_target(model, dict(settings))
    except Exception as exc:
        return {
            "status": "error", "wire": "", "reasoning_efforts": [],
            "reasoning_off_supported": False, "results": {},
            "probed_at": utc_now_iso(), "error": str(exc),
        }
    return probe_thinking_capabilities(
        target, settings=settings, inference_tasks=inference_tasks, timeout=timeout,
        inherit_usage_scope=inherit_usage_scope,
    )


def _merge_deployment_record(
    live: dict[str, Any], *, region: str, registry_limits: dict[str, Any] | None,
    prior: Mapping[str, Any] | None, observed_at: str,
) -> dict[str, Any]:
    same = _same_deployment_identity(prior, live)
    prior_dict = dict(prior) if isinstance(prior, Mapping) else {}
    entry: dict[str, Any] = {
        "id": live["id"], "model_name": live["model_name"], "model_version": live["model_version"],
        "publisher": live["publisher"], "sku": live.get("sku"), "capabilities": dict(live.get("capabilities") or {}),
        "api_source": live.get("api_source") or "foundry_v1", "region": region or str(prior_dict.get("region") or ""),
    }
    if registry_limits is not None:
        entry.update({
            "registry": registry_limits.get("registry") or "",
            "context_window": registry_limits.get("context_window") or (prior_dict.get("context_window", 0) if same else 0),
            "max_input_tokens": registry_limits.get("max_input_tokens") or (prior_dict.get("max_input_tokens", 0) if same else 0),
            "max_output_tokens": registry_limits.get("max_output_tokens") or (prior_dict.get("max_output_tokens", 0) if same else 0),
            "inference_tasks": list(registry_limits.get("inference_tasks") or (prior_dict.get("inference_tasks") or [] if same else [])),
            "limits_source": "azure_foundry_registry", "limits_observed_at": observed_at,
        })
        mods = registry_limits.get("input_modalities") or (prior_dict.get("input_modalities") if same else None)
        if isinstance(mods, list) and mods:
            entry["input_modalities"] = list(mods)
    elif same:
        for key in _LIMIT_FIELDS:
            if key in prior_dict:
                entry[key] = prior_dict[key]
    else:
        entry.update({"registry": _foundry_registry_name(live["publisher"], live["model_name"]),
                      "context_window": 0, "max_input_tokens": 0, "max_output_tokens": 0, "inference_tasks": []})
    if same:
        for key in ("thinking_probe", "reasoning_efforts", "reasoning_off_supported"):
            if key in prior_dict:
                entry[key] = prior_dict[key]
    return entry


def _apply_probe_result(entry: dict[str, Any], probe_result: dict[str, Any], *, prior: Mapping[str, Any] | None) -> None:
    status = str(probe_result.get("status") or "")
    same = _same_deployment_identity(prior, entry)
    prior_probe = (prior.get("thinking_probe") if isinstance(prior, Mapping) else None) or {}
    had_confirmed = same and isinstance(prior_probe, Mapping) and prior_probe.get("status") == "ok"
    if status == "ok":
        entry["thinking_probe"] = probe_result
        entry["reasoning_efforts"] = list(probe_result.get("reasoning_efforts") or [])
        entry["reasoning_off_supported"] = bool(probe_result.get("reasoning_off_supported"))
    elif status == "transient_error":
        if had_confirmed:
            entry["last_probe_error"] = {"status": "transient_error", "probed_at": probe_result.get("probed_at") or utc_now_iso(),
                                         "error": probe_result.get("error") or ""}
        else:
            entry["thinking_probe"] = probe_result
            entry.pop("reasoning_efforts", None)
            entry.pop("reasoning_off_supported", None)
    elif not had_confirmed:
        entry["thinking_probe"] = probe_result


def _save_origin_catalog(
    drive_root: Any, origin: str, *, region: str, deployments: dict[str, dict[str, Any]],
    refreshed_at: str, replace_all: bool,
    listing_complete: bool | None = None, expected_revision: int | None = None,
    expected_row_versions: Mapping[str, tuple[str, str]] | None = None,
) -> dict[str, Any] | None:
    from ouroboros.capability_evidence import _load, _save, _store_transaction

    with _store_transaction(drive_root):
        data = _load(drive_root)
        catalogs = data.setdefault("foundry_catalog", {})
        existing = catalogs.get(origin) if isinstance(catalogs.get(origin), dict) else {}
        existing_rev = int(existing.get("revision") or 0)
        if expected_revision is not None and existing_rev != expected_revision:
            return None
        existing_deps = dict(existing.get("deployments") or {})
        if expected_row_versions is not None:
            for dep_id, expected_ver in expected_row_versions.items():
                cur = existing_deps.get(dep_id)
                cur_ver = (
                    (str(cur.get("model_name") or ""), str(cur.get("model_version") or ""))
                    if isinstance(cur, Mapping)
                    else ("", "")
                )
                if cur_ver != expected_ver:
                    return None
        is_complete = (
            bool(listing_complete)
            if listing_complete is not None
            else (True if replace_all else bool(existing.get("listing_complete", False)))
        )
        record = {
            "origin": origin,
            "region": region or str(existing.get("region") or ""),
            "refreshed_at": refreshed_at,
            "revision": existing_rev + 1,
            "listing_complete": is_complete,
            "deployments": dict(deployments) if replace_all else {**existing_deps, **deployments},
        }
        catalogs[origin] = record
        if not _save(drive_root, data):
            raise OSError("Could not persist foundry_catalog")
        return dict(record)


def _record_foundry_image_input(
    connections: Mapping[str, dict[str, Any]], deployments: Mapping[str, Mapping[str, Any]],
    *, timeout: float = 10.0,
) -> None:
    if not connections or not deployments:
        return
    try:
        from ouroboros.vision_routing import record_catalog_image_input
    except Exception:
        return
    for kind, conn in connections.items():
        base_url = str(conn.get("base_url") or "").strip()
        if not base_url:
            continue
        want_anthropic = kind == "anthropic"
        rows: list[dict[str, Any]] = []
        missing_openai: list[tuple[str, str]] = []
        for dep_id, dep in deployments.items():
            if not isinstance(dep, Mapping) or _is_anthropic_deployment(dep) != want_anthropic:
                continue
            row: dict[str, Any] = {"id": str(dep.get("id") or dep_id)}
            mods = dep.get("input_modalities")
            caps = dep.get("capabilities") if isinstance(dep.get("capabilities"), Mapping) else {}
            if isinstance(mods, list) and mods:
                row["input_modalities"] = list(mods)
            elif isinstance(caps.get("input_modalities"), list) and caps["input_modalities"]:
                row["input_modalities"] = list(caps["input_modalities"])
            elif isinstance(caps.get("supports_vision"), bool):
                row["supports_vision"] = caps["supports_vision"]
            elif isinstance(caps.get("image_input"), Mapping):
                row["capabilities"] = {"image_input": dict(caps["image_input"])}
            else:
                if not want_anthropic and _is_chat_probeable_deployment(dep):
                    missing_openai.append((str(dep.get("id") or dep_id), str(dep.get("model_name") or dep_id)))
                continue
            rows.append(row)
        if rows:
            record_catalog_image_input(
                kind, base_url, rows,
                source="Azure Foundry Model Registry",
                api_key=str(conn.get("api_key") or ""),
            )
        if missing_openai and not want_anthropic:
            api_key = str(conn.get("api_key") or "").strip()
            try:
                import httpx
                from ouroboros.net_transport import verify_kwargs
                hdrs = {"Authorization": f"Bearer {api_key}"} if api_key else None
                with httpx.Client(timeout=min(float(timeout), 10.0), **verify_kwargs()) as http:
                    resp = http.get(f"{base_url.rstrip('/')}/models", headers=hdrs)
                    if resp.status_code == 200:
                        payload = resp.json()
                        raw = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), list) else []
                        by_id = {str(r.get("id") or "").strip(): r for r in raw if isinstance(r, dict) and str(r.get("id") or "").strip()}
                        fallback_rows = []
                        for dep_id, base_model in missing_openai:
                            meta = by_id.get(base_model) or by_id.get(dep_id)
                            if isinstance(meta, dict):
                                fallback_rows.append({**meta, "id": dep_id})
                        if fallback_rows:
                            record_catalog_image_input(
                                kind, base_url, fallback_rows,
                                source="the Azure OpenAI /models catalog",
                                api_key=api_key,
                            )
            except Exception:
                log.debug("Foundry /models image-input fallback skipped for %s", base_url, exc_info=True)


# --- On-demand ensure & explicit refresh --------------------------------------


def _discover_foundry_connections(
    settings: Mapping[str, Any], *, connection_filter: str = "", model_filter: str = "",
) -> tuple[dict[str, dict[str, Any]], str]:
    from ouroboros.llm_routing import resolve_target
    from ouroboros.provider_connections import configured_connections

    conn_filter = str(connection_filter or "").strip().lower()
    raw_model = str(model_filter or "").strip()
    target_dep, route_kind, route_conn = "", "", ""
    if raw_model:
        if "::" in raw_model:
            parsed = parse_model_route(raw_model)
            route_kind, route_conn, target_dep = parsed.kind, parsed.connection, parsed.model.strip()
        else:
            target_dep = raw_model

    origins: dict[str, dict[str, Any]] = {}
    for kind, conn_name in configured_connections(settings):
        if kind not in {"openai-compatible", "anthropic"}:
            continue
        cid = connection_id(kind, conn_name)
        if conn_filter and conn_filter not in {cid.lower(), conn_name.lower()}:
            continue
        if route_kind and (kind != route_kind or conn_name != route_conn):
            continue
        try:
            target = resolve_target(f"{kind}@{conn_name}::probe" if conn_name else f"{kind}::probe", dict(settings))
        except Exception:
            continue
        base_url, api_key = str(target.get("base_url") or "").strip(), str(target.get("api_key") or "").strip()
        origin_key = _normalize_origin(azure_foundry_origin(base_url))
        if not origin_key:
            continue
        bucket = origins.setdefault(origin_key, {"origin": origin_key, "api_key": api_key, "connections": {}})
        bucket["api_key"] = bucket["api_key"] or api_key
        bucket["connections"][kind] = {"kind": kind, "name": conn_name, "id": cid, "base_url": base_url, "api_key": api_key}
    return origins, target_dep


def _route_for_deployment(dep: Mapping[str, Any], connections: Mapping[str, dict[str, Any]]) -> str:
    preferred_kind = "anthropic" if _is_anthropic_deployment(dep) else "openai-compatible"
    conn = connections.get(preferred_kind)
    dep_id = str(dep.get("id") or "").strip()
    if not conn or not dep_id:
        return ""
    name = str(conn.get("name") or "").strip()
    return f"{preferred_kind}@{name}::{dep_id}" if name else f"{preferred_kind}::{dep_id}"


def ensure_foundry_origin_cataloged(
    drive_root: Any, *, origin: str, api_key: str, provider_kind: str = "",
    probe_thinking: bool = False, settings: Mapping[str, Any] | None = None, timeout: float = 20.0,
) -> dict[str, Any] | None:
    """Populate the Foundry catalog for ``origin`` if not already cached (zero network I/O when cached)."""
    origin_key = _normalize_origin(origin)
    if not origin_key:
        return None
    existing = read_cached_foundry_catalog(drive_root, origin_key)
    if existing and existing.get("deployments") and existing.get("listing_complete") is not False:
        return existing

    with _flight_lock(("origin", origin_key)):
        existing = read_cached_foundry_catalog(drive_root, origin_key)
        if existing and existing.get("deployments") and existing.get("listing_complete") is not False:
            return existing
        deployments, region = fetch_foundry_deployments(origin_key, api_key, timeout=timeout)
        if deployments is None:
            return None
        now = utc_now_iso()
        conns = ((_discover_foundry_connections(settings)[0].get(origin_key) or {}).get("connections") or {}) if settings is not None else {}
        dep_map: dict[str, dict[str, Any]] = {}
        for live in deployments:
            reg = fetch_foundry_registry_limits(region, live["publisher"], live["model_name"], live["model_version"], timeout=min(float(timeout), 10.0))
            entry = _merge_deployment_record(live, region=region, registry_limits=reg, prior=None, observed_at=now)
            if probe_thinking and settings is not None and _is_chat_probeable_deployment(entry):
                if not provider_kind or (provider_kind == "anthropic") == _is_anthropic_deployment(entry):
                    if route_model := _route_for_deployment(entry, conns):
                        _apply_probe_result(entry, _run_thinking_probe(
                            route_model, settings=settings, inference_tasks=entry.get("inference_tasks") or (), timeout=timeout,
                        ), prior=None)
            dep_map[entry["id"]] = entry
        saved = _save_origin_catalog(
            drive_root, origin_key, region=region, deployments=dep_map,
            refreshed_at=now, replace_all=True, listing_complete=True,
        )
        if saved and conns:
            _record_foundry_image_input(conns, saved.get("deployments") or {})
        return saved


def ensure_foundry_model_cataloged(
    drive_root: Any, *, model: str, base_url: str, api_key: str, provider: str,
    settings: Mapping[str, Any] | None = None, probe_thinking: bool = False,
    allow_fetch: bool = True, timeout: float = 20.0, inherit_usage_scope: bool = False,
) -> dict[str, Any] | None:
    """Lazy on-demand single-model catalog lookup with per-``(origin, deployment_id)`` single-flight lock."""
    origin_key, dep_id = _normalize_origin(azure_foundry_origin(base_url)), _bare_deployment_id(model)
    if not origin_key or not dep_id:
        return None

    def _sufficient(entry: dict[str, Any] | None) -> bool:
        if entry is None:
            return False
        if not probe_thinking:
            return True
        probe = entry.get("thinking_probe")
        return (isinstance(probe, dict) and probe.get("status") == "ok") or _probe_in_transient_cooldown(entry)

    cached = read_cached_foundry_deployment(drive_root, origin_key, dep_id)
    if _sufficient(cached) or not allow_fetch:
        return cached

    with _flight_lock(("model", origin_key, dep_id)):
        origin_snapshot = read_cached_foundry_catalog(drive_root, origin_key) or {}
        expected_rev = int(origin_snapshot.get("revision") or 0)
        cached = (
            dict(origin_snapshot["deployments"][dep_id])
            if isinstance(origin_snapshot.get("deployments"), dict) and isinstance(origin_snapshot["deployments"].get(dep_id), dict)
            else None
        )
        if _sufficient(cached):
            return cached
        now = utc_now_iso()
        entry = dict(cached) if cached is not None else None
        region = str((cached or {}).get("region") or origin_snapshot.get("region") or "")
        if entry is None:
            deployments, fetched_region = fetch_foundry_deployments(origin_key, api_key, timeout=timeout)
            live = next((d for d in (deployments or ()) if d["id"] == dep_id), None)
            if live is None:
                return None
            region = fetched_region or region
            reg = fetch_foundry_registry_limits(region, live["publisher"], live["model_name"], live["model_version"], timeout=min(float(timeout), 10.0))
            entry = _merge_deployment_record(live, region=region, registry_limits=reg, prior=cached, observed_at=now)
        if probe_thinking and _is_chat_probeable_deployment(entry):
            if settings is None:
                from ouroboros.config import load_settings
                settings = load_settings(migrate=False)
            probe_kwargs: dict[str, Any] = {
                "settings": settings, "inference_tasks": entry.get("inference_tasks") or (), "timeout": timeout,
            }
            if inherit_usage_scope:
                probe_kwargs["inherit_usage_scope"] = True
            _apply_probe_result(entry, _run_thinking_probe(model, **probe_kwargs), prior=cached)
        expected_row = (
            (str(cached.get("model_name") or ""), str(cached.get("model_version") or ""))
            if isinstance(cached, Mapping)
            else ("", "")
        )
        saved = _save_origin_catalog(
            drive_root, origin_key, region=region, deployments={dep_id: entry},
            refreshed_at=now, replace_all=False, expected_revision=expected_rev,
            expected_row_versions={dep_id: expected_row},
        )
        if saved is None:
            return read_cached_foundry_deployment(drive_root, origin_key, dep_id)
        return dict(saved["deployments"][dep_id])


def _origin_summary(
    origin: str, region: str, *, saved: bool, discovered: int = 0, pruned: list[str] | None = None,
    attempted: int = 0, confirmed: int = 0, failed: int = 0, preserved: int = 0,
    limits_unavailable: int = 0, probes_cooling_down: int = 0,
    errors: list[str] | None = None, deployments: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "origin": origin, "region": region, "saved": saved, "discovered": discovered,
        "pruned": list(pruned or []), "probed": confirmed, "probed_attempted": attempted,
        "probed_confirmed": confirmed, "probed_failed": failed, "preserved_probes": preserved,
        "limits_unavailable": limits_unavailable, "probes_cooling_down": probes_cooling_down,
        "errors": list(errors or []), "deployments": dict(deployments or {}),
    }


def refresh_foundry_catalog(
    drive_root: Any, *, settings: Mapping[str, Any], connection: str = "", model: str = "",
    probe_thinking: bool = True, force_probe: bool = False, timeout: float = 20.0,
) -> dict[str, Any]:
    """Explicit on-demand catalog refresh across configured Azure Foundry connections."""
    origins, target_dep = _discover_foundry_connections(settings, connection_filter=connection, model_filter=model)
    now, origin_summaries, all_pruned, all_errors = utc_now_iso(), [], [], []
    total_discovered = total_attempted = total_confirmed = total_failed = 0
    all_saved = True

    for origin_key, info in origins.items():
        origin_errors: list[str] = []
        prior_catalog = read_cached_foundry_catalog(drive_root, origin_key) or {}
        prior_deps = prior_catalog.get("deployments") if isinstance(prior_catalog.get("deployments"), dict) else {}

        with _flight_lock(("origin", origin_key)):
            try:
                deployments, region = fetch_foundry_deployments(origin_key, info["api_key"], timeout=timeout)
            except Exception as exc:
                err = f"{origin_key}: deployment listing failed ({type(exc).__name__}: {exc})"
                origin_errors.append(err); all_errors.append(err); all_saved = False
                origin_summaries.append(_origin_summary(origin_key, str(prior_catalog.get("region") or ""), saved=False, errors=origin_errors))
                continue
            if deployments is None:
                err = f"{origin_key}: deployments endpoint unavailable or returned an invalid payload"
                origin_errors.append(err); all_errors.append(err); all_saved = False
                origin_summaries.append(_origin_summary(origin_key, region or str(prior_catalog.get("region") or ""), saved=False, errors=origin_errors))
                continue

            live_by_id = {d["id"]: d for d in deployments}
            selected_ids = ([target_dep] if target_dep in live_by_id else []) if target_dep else list(live_by_id)
            pruned = [] if target_dep else sorted(set(prior_deps) - set(live_by_id))
            updated_deps: dict[str, dict[str, Any]] = {}
            attempted = confirmed = failed = preserved = limits_unavailable = probes_cooling_down = 0

            for dep_id in selected_ids:
                live = live_by_id[dep_id]
                prior_entry = prior_deps.get(dep_id) if isinstance(prior_deps.get(dep_id), dict) else None
                reg = fetch_foundry_registry_limits(region, live["publisher"], live["model_name"], live["model_version"], timeout=min(float(timeout), 10.0))
                entry = _merge_deployment_record(live, region=region, registry_limits=reg, prior=prior_entry, observed_at=now)
                if _is_chat_probeable_deployment(entry) and reg is None and not (isinstance(entry.get("context_window"), int) and entry["context_window"] > 0):
                    limits_unavailable += 1
                    msg = f"{dep_id}: Foundry Registry limits unavailable"
                    origin_errors.append(msg); all_errors.append(msg)
                if probe_thinking and _is_chat_probeable_deployment(entry):
                    same_id = _same_deployment_identity(prior_entry, entry)
                    prior_probe = (prior_entry or {}).get("thinking_probe") if same_id else None
                    if not force_probe and isinstance(prior_probe, dict) and prior_probe.get("status") == "ok":
                        preserved += 1
                    elif not force_probe and same_id and _probe_in_transient_cooldown(prior_entry):
                        probes_cooling_down += 1
                        msg = f"{dep_id}: thinking probe still in transient-error cooldown (unconfirmed)"
                        origin_errors.append(msg); all_errors.append(msg)
                    elif route_model := _route_for_deployment(entry, info["connections"]):
                        probe_res = _run_thinking_probe(
                            route_model, settings=settings, inference_tasks=entry.get("inference_tasks") or (), timeout=timeout,
                        )
                        _apply_probe_result(entry, probe_res, prior=prior_entry)
                        attempted += 1
                        if probe_res.get("status") == "ok":
                            confirmed += 1
                        else:
                            failed += 1
                            msg = f"{route_model}: thinking probe {probe_res.get('status')}: {probe_res.get('error')}"
                            origin_errors.append(msg); all_errors.append(msg)
                updated_deps[dep_id] = entry

            origin_saved, saved_record = False, None
            try:
                saved_record = _save_origin_catalog(
                    drive_root, origin_key, region=region, deployments=updated_deps, refreshed_at=now,
                    replace_all=not bool(target_dep), listing_complete=True if not target_dep else None,
                )
                origin_saved = saved_record is not None
            except (OSError, TimeoutError) as exc:
                err = f"{origin_key}: failed to persist catalog ({type(exc).__name__}: {exc})"
                origin_errors.append(err); all_errors.append(err); all_saved = False

            if origin_saved and saved_record is not None:
                _record_foundry_image_input(info["connections"], saved_record.get("deployments") or {}, timeout=timeout)

            total_discovered += len(selected_ids); total_attempted += attempted
            total_confirmed += confirmed; total_failed += failed; all_pruned.extend(pruned)
            origin_summaries.append(_origin_summary(
                origin_key, region, saved=origin_saved, discovered=len(selected_ids), pruned=pruned,
                attempted=attempted, confirmed=confirmed, failed=failed, preserved=preserved,
                limits_unavailable=limits_unavailable, probes_cooling_down=probes_cooling_down,
                errors=origin_errors, deployments=updated_deps,
            ))

    return {
        "ok": len(all_errors) == 0 and all_saved, "saved": all_saved, "refreshed_at": now,
        "origins": origin_summaries, "discovered": total_discovered, "pruned": all_pruned,
        "probed": total_confirmed, "probed_attempted": total_attempted,
        "probed_confirmed": total_confirmed, "probed_failed": total_failed, "errors": all_errors,
    }


__all__ = [
    "FOUNDRY_DEPLOYMENTS_V1_PATH", "FOUNDRY_REGISTRY_URL_TEMPLATE",
    "ensure_foundry_model_cataloged", "ensure_foundry_origin_cataloged",
    "fetch_foundry_deployments", "fetch_foundry_registry_limits",
    "foundry_response_limit", "foundry_window_evidence",
    "read_cached_foundry_catalog", "read_cached_foundry_deployment",
    "read_cached_route_capabilities", "refresh_foundry_catalog",
]
