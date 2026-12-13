"""Which models answer the Decisions wire, and where: shared by catalog discovery and ``decide()``.

A decision model returns typed choice/predicate/score answers and no prose. Two vendor wire
protocols serve them (both verified live on 2026-12-13):

- ``openai_decisions``: the OpenAI Decisions API, ``POST …/v1/decisions`` with ``input`` and an
  ordered ``questions`` list. GitHub Copilot ``gpt-6-luna-decisions``; Azure OpenAI ``gpt-6-luna``.
- ``systemone``: Microsoft's System-One API, ``POST …/systemone`` with ``state`` and a named
  ``questions`` map. Azure Foundry ``Microsoft-Decision-1.1`` deployments; Copilot
  ``microsoft-decision-1-1``.

The protocol is read from provider metadata, never from a route name: Copilot's ``/models`` row
states ``supported_endpoints``; an Azure Foundry deployment names its base model, and Microsoft's
documentation (read 2026-12-13) names the base models each Azure API serves. That last table is a
dated vendor fact, extended when Microsoft extends it.
"""

from __future__ import annotations

from urllib.parse import urlsplit

OPENAI_DECISIONS = "openai_decisions"
SYSTEMONE = "systemone"
DECISION_PROTOCOLS = (OPENAI_DECISIONS, SYSTEMONE)

AZURE_FOUNDRY_HOST_SUFFIXES = (".openai.azure.com", ".services.ai.azure.com", ".cognitiveservices.azure.com")
# The data-plane deployment list answers an API key only on this preview version (newer versions
# moved listing to the ARM management plane; observed 2026-12-13).
AZURE_DEPLOYMENTS_API_VERSION = "2023-03-15-preview"

# Microsoft docs, 2026-12-13: "/openai/v1/decisions … Currently, gpt-6-luna is the only supported
# model"; Microsoft-Decision-1.x is served only by "/providers/microsoft/v1/systemone".
_FOUNDRY_OPENAI_DECISION_BASE_MODELS = ("gpt-6-luna",)
_FOUNDRY_SYSTEMONE_BASE_PREFIX = "microsoft-decision"

_ENDPOINT_PROTOCOLS = {"/v1/decisions": OPENAI_DECISIONS, "/v1/systemone": SYSTEMONE}


def azure_foundry_origin(base_url: str, *, expected_suffix: str = "") -> str:
    """``scheme://host`` of an Azure Foundry endpoint (path suffix optional), else ''."""
    parts = urlsplit(str(base_url or "").strip())
    host = (parts.hostname or "").lower()
    path = parts.path.rstrip("/").lower()
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return ""
    if not any(host.endswith(suffix) for suffix in AZURE_FOUNDRY_HOST_SUFFIXES):
        return ""
    if expected_suffix and not path.endswith(expected_suffix):
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def listed_decision_protocol(item: dict) -> str:
    """Protocol a ``/models`` row declares through ``supported_endpoints`` (Copilot), else ''."""
    endpoints = item.get("supported_endpoints") if isinstance(item, dict) else None
    if not isinstance(endpoints, list):
        return ""
    return next((_ENDPOINT_PROTOCOLS[path] for path in endpoints if path in _ENDPOINT_PROTOCOLS), "")


def foundry_decision_protocol(base_model: str) -> str:
    """Protocol an Azure Foundry deployment of ``base_model`` answers, else ''."""
    name = str(base_model or "").strip().lower()
    if name.startswith(_FOUNDRY_SYSTEMONE_BASE_PREFIX):
        return SYSTEMONE
    if any(name == base or name.startswith(f"{base}-") for base in _FOUNDRY_OPENAI_DECISION_BASE_MODELS):
        return OPENAI_DECISIONS
    return ""


def decision_endpoint(base_url: str, protocol: str) -> str:
    """The exact POST URL of ``protocol`` on a connection whose chat ``base_url`` is given."""
    root = str(base_url or "").strip().rstrip("/")
    if protocol == SYSTEMONE:
        origin = azure_foundry_origin(root)
        if origin:
            return f"{origin}/providers/microsoft/v1/systemone"
        return f"{root.removesuffix('/v1')}/v1/systemone"
    if protocol == OPENAI_DECISIONS:
        return f"{root}/decisions" if root.endswith("/v1") else f"{root}/v1/decisions"
    raise ValueError(f"unknown decision protocol: {protocol!r}")


__all__ = [
    "AZURE_DEPLOYMENTS_API_VERSION", "AZURE_FOUNDRY_HOST_SUFFIXES", "DECISION_PROTOCOLS",
    "OPENAI_DECISIONS", "SYSTEMONE", "azure_foundry_origin", "decision_endpoint",
    "foundry_decision_protocol", "listed_decision_protocol",
]
