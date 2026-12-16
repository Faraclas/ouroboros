"""Copilot model-catalog observations, separate from inference and billing policy.

The versioned catalog advertises route/account-specific limits. A pricing-tier
threshold is not a context limit and an advertisement is not a successful send.
"""
from __future__ import annotations

from fractions import Fraction
from hashlib import sha256
import json
from math import isfinite
from typing import Any

from ouroboros.copilot_responses import copilot_endpoint

CATALOG_VERSION = "2026-08-01"
_PRICE_FIELDS = ("input_price", "output_price", "cache_read_price", "cache_write_price", "cache_write_1h_price")
_TIER_NAMES = ("default", "long_context")


def metadata_scope(base_url: str, api_key: Any) -> str:
    """Bind cached catalog facts to the key sent, endpoint and requested version; never retain the key."""
    key = str(api_key or "")
    if not key or not copilot_endpoint(base_url):
        return ""
    payload = [str(base_url).rstrip("/"), CATALOG_VERSION, key]
    return sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def _positive(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _object(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _price(value: Any) -> bool:
    return (type(value) is int and value >= 0) or (type(value) is float and isfinite(value) and value >= 0)


def _catalog_pricing(prices: dict) -> tuple[dict, dict, bool | None]:
    tiers, catalog = {}, {}
    raw = {name: _object(prices.get(name)) for name in _TIER_NAMES}
    for name, tier in raw.items():
        if not tier:
            continue
        # Preserve the old threshold-only compatibility alias, without turning
        # it into an explicitly advertised max_prompt_tokens field.
        threshold = _positive(tier.get("max_prompt_tokens")) or _positive(tier.get("context_max"))
        if threshold:
            tiers[name] = threshold
        values = {key: tier[key] for key in _PRICE_FIELDS if _price(tier.get(key))}
        if prompt := _positive(tier.get("max_prompt_tokens")):
            values["max_prompt_tokens"] = prompt
        # CAPI can publish one batch size on token_prices for all its tiers.
        # An explicit tier value wins; a malformed override is not evidence.
        if batch := _positive(tier.get("batch_size", prices.get("batch_size"))):
            values["batch_size"] = batch
        if values:
            catalog[name] = values

    standard, long = (catalog.get(name, {}) for name in _TIER_NAMES)
    if not standard.get("batch_size") or not long.get("batch_size"):
        return tiers, catalog, None
    # Relative rates don't require knowing the currency. A missing optional
    # field on both sides is not a quote of zero; one-sided or malformed prices
    # cannot prove flatness. A comparable increase suffices to prove a surcharge.
    unknown = False
    for key in _PRICE_FIELDS:
        if key in standard and key in long:
            long_rate = Fraction(str(long[key])) / long["batch_size"]
            standard_rate = Fraction(str(standard[key])) / standard["batch_size"]
            if long_rate > standard_rate:
                return tiers, catalog, True
        elif key in {"input_price", "output_price"} or any(key in tier for tier in raw.values()):
            unknown = True
    return tiers, catalog, None if unknown else False


def _ordered_efforts(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple, set)):
        return []
    from ouroboros.settings_scales import EFFORT_SCALE

    present = {str(v).strip().lower() for v in raw if isinstance(v, str) and str(v).strip()}
    return [tier for tier in EFFORT_SCALE if tier in present]


def catalog_item_capabilities(row: Any) -> dict[str, Any]:
    """Extract context/output limits, pricing tiers, and EFFORT_SCALE-ordered reasoning efforts from one /models row."""
    item = _object(row)
    caps = _object(item.get("capabilities"))
    limits = _object(caps.get("limits"))
    supports = _object(caps.get("supports"))
    prices = _object(_object(item.get("billing")).get("token_prices"))
    tiers, _catalog_prices, _surcharge = _catalog_pricing(prices)
    raw_efforts = supports.get("reasoning_effort")
    if not isinstance(raw_efforts, (list, tuple, set)):
        raw_efforts = supports.get("reasoning_efforts")
    if not isinstance(raw_efforts, (list, tuple, set)):
        raw_efforts = item.get("reasoning_efforts")
    efforts = _ordered_efforts(raw_efforts)
    off_supported = bool("none" in efforts or supports.get("reasoning_off") is True)
    return {
        "context_window": _positive(limits.get("max_context_window_tokens")),
        "max_input_tokens": _positive(limits.get("max_prompt_tokens")),
        "max_output_tokens": _positive(limits.get("max_output_tokens")),
        "max_non_streaming_output_tokens": _positive(limits.get("max_non_streaming_output_tokens")),
        "pricing_tiers": tiers,
        "reasoning_efforts": efforts,
        "reasoning_off_supported": off_supported,
    }


def catalog_limits(payload: Any, model: str) -> dict | None:
    """Extract exact-model advertised values; ambiguous duplicate IDs are not evidence."""
    from ouroboros.provider_models import parse_model_route

    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return None
    wanted = {str(model), parse_model_route(model).model}
    matches = [row for row in items if isinstance(row, dict) and str(row.get("id") or "") in wanted]
    if len(matches) != 1:
        return None
    row = matches[0]
    item_caps = catalog_item_capabilities(row)
    prices = _object(_object(row.get("billing")).get("token_prices"))
    tiers, catalog_prices, surcharge = _catalog_pricing(prices)
    out = {
        "total": item_caps["context_window"],
        "input": item_caps["max_input_tokens"],
        "output": item_caps["max_output_tokens"],
        "non_streaming_output": item_caps["max_non_streaming_output_tokens"],
        "tokenizer": str(_object(row.get("capabilities")).get("tokenizer") or ""),
        "preferred_tier": str(prices.get("preferred_tier") or ""),
        "pricing_tiers": tiers,
        "catalog_prices": catalog_prices,
        "has_long_context_surcharge": surcharge,
        "version": CATALOG_VERSION,
    }
    if item_caps["reasoning_efforts"]:
        out["reasoning_efforts"] = item_caps["reasoning_efforts"]
        out["reasoning_off_supported"] = item_caps["reasoning_off_supported"]
    return out


def fetch_catalog_limits(model: str, base_url: str, api_key: str) -> dict | None:
    """One versioned GET using the actual route credential; never changes inference headers."""
    if not metadata_scope(base_url, api_key):
        return None
    import httpx
    from ouroboros.net_transport import copilot_compatible_headers, verify_kwargs

    headers = {**copilot_compatible_headers(base_url, api_key),
               "Authorization": f"Bearer {api_key}", "X-GitHub-Api-Version": CATALOG_VERSION}
    response = httpx.get(str(base_url).rstrip("/") + "/models", headers=headers,
                         timeout=5.0, **verify_kwargs())
    response.raise_for_status()
    payload = response.json()
    from ouroboros.vision_routing import record_catalog_image_input

    rows = payload.get("data") if isinstance(payload, dict) else payload
    record_catalog_image_input("openai-compatible", base_url, rows,
                               source="the OpenAI-compatible gateway's /models", api_key=api_key)
    return catalog_limits(payload, model)
