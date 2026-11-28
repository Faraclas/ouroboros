"""Web search tool — OpenAI Responses API with LLM-first overridable defaults."""

from __future__ import annotations

import json
import logging
import pathlib
import time
from dataclasses import replace
from typing import Any, Dict, List, Optional

from ouroboros.pricing import normalize_usage_cost
from ouroboros._usage_response import (
    failed_chat_completion, provider_cost_value, refusal_conflicts, refusal_failure_payload,
    search_failure_usage, typed_search_refusal,
)
from ouroboros.tools.registry import ToolContext, ToolEntry
from ouroboros.transport_custody import _capture_on_chain, is_processing_refusal, release_pre_dispatch_attempt
from ouroboros.usage_accounting import (
    PhysicalAttemptCapture,
    UsageAccountingError,
    UsageScope,
    capture_attempt_ids,
    current_usage_scope,
    mark_dispatched,
    mark_unresolved,
    release_attempt,
    reserve_attempt,
    settle_attempt,
)
from ouroboros.utils import sanitize_tool_result_for_log, utc_now_iso
from ouroboros.config import runtime_setting

log = logging.getLogger(__name__)

from ouroboros.search_routes import SEARCH_MODELS, resolve_web_search_route

DEFAULT_SEARCH_MODEL = SEARCH_MODELS["openai"]
DEFAULT_SEARCH_CONTEXT_SIZE = "medium"
DEFAULT_REASONING_EFFORT = "high"


def _wrapped_provider_error(provider: str, exc: Exception) -> RuntimeError:
    """Sanitize a provider error without dropping its physical-attempt fact."""
    detail = sanitize_tool_result_for_log(str(exc))[:500]
    wrapped = RuntimeError(f"{provider} web search failed ({type(exc).__name__}): {detail}")
    wrapped.ledger_attempt_ids = list(getattr(exc, "ledger_attempt_ids", []) or [])
    capture = _capture_on_chain(exc)
    if isinstance(capture, PhysicalAttemptCapture):
        setattr(wrapped, "physical_attempt_capture", capture)
    return wrapped


def _provider_outcome_is_unknown(exc: Exception) -> bool:
    """Whether another leg might repeat a search. Settlement alone says nothing about that."""
    return refusal_conflicts(exc)


def _unknown_provider_outcome(backend: str, attempt_ids=()) -> str:
    return json.dumps({
        "error": (
            f"{backend} web search was dispatched but its provider outcome is unknown; "
            "no retry or paid fallback was sent."
        ),
        "backend": backend,
        "reason_code": "provider_outcome_unknown",
        "ledger_attempt_ids": list(attempt_ids),
    }, ensure_ascii=False, indent=2)


def _unusable_reply(backend: str, error: BaseException, attempt_ids) -> str:
    return json.dumps({
        "backend": backend,
        "error": sanitize_tool_result_for_log(str(error))[:500],
        "reason_code": "provider_response_failed",
        "ledger_attempt_ids": list(attempt_ids),
    })


def _web_search_transport_timeout(ctx: Any) -> float:
    """One per-attempt dead-socket bound, narrowed by the owner deadline."""
    from ouroboros.config import get_websearch_timeout_sec
    from ouroboros.deadline_utils import transport_timeout_with_deadline
    from ouroboros.task_pacing import effective_finalization_reserve_sec

    metadata = getattr(ctx, "task_metadata", {})
    deadline_at = metadata.get("deadline_at") if isinstance(metadata, dict) else None
    return transport_timeout_with_deadline(
        get_websearch_timeout_sec(),
        deadline_at=deadline_at,
        reserve_sec=effective_finalization_reserve_sec(ctx),
    )


def _web_search_deadline_exhausted(ctx: Any) -> bool:
    from ouroboros.deadline_utils import owner_deadline_exhausted_for_context
    from ouroboros.task_pacing import effective_finalization_reserve_sec
    return owner_deadline_exhausted_for_context(ctx, reserve_sec=effective_finalization_reserve_sec(ctx))


def _web_search_deadline_result() -> str:
    return json.dumps({
        "error": "web_search skipped: owner deadline leaves no dispatch window",
        "reason_code": "deadline_exhausted",
        "backend": "web_search",
    }, ensure_ascii=False, indent=2)


def _accounting_scope(ctx: ToolContext, source: str) -> UsageScope:
    bound_scope = current_usage_scope()
    if bound_scope is not None:
        return replace(bound_scope, category="web_search", source=source)

    metadata = getattr(ctx, "task_metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}
    raw_task_id = getattr(ctx, "task_id", "") or metadata.get("task_id") or ""
    task_id = str(raw_task_id) if isinstance(raw_task_id, (str, int)) else ""
    raw_root_task_id = metadata.get("root_task_id") or task_id
    root_task_id = str(raw_root_task_id) if isinstance(raw_root_task_id, (str, int)) else task_id
    raw_parent_task_id = metadata.get("parent_task_id") or ""
    raw_drive_root = (
        metadata.get("budget_drive_root") or getattr(ctx, "budget_drive_root", "")
        or getattr(ctx, "drive_root", None)
    )
    drive_root = raw_drive_root if isinstance(raw_drive_root, (str, pathlib.Path)) else None
    return UsageScope(
        drive_root=drive_root,
        task_id=task_id,
        root_task_id=root_task_id,
        parent_task_id=(str(raw_parent_task_id) if isinstance(raw_parent_task_id, (str, int)) else ""),
        category="web_search",
        source=source,
    )


def _obj_to_plain(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _obj_to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_obj_to_plain(item) for item in value]
    if hasattr(value, "model_dump"):
        try:
            return _obj_to_plain(value.model_dump())
        except Exception:
            pass
    if hasattr(value, "__dict__"):
        return {
            str(k): _obj_to_plain(v)
            for k, v in vars(value).items()
            if not str(k).startswith("_")
        }
    return str(value)


def _extract_sources_from_response(resp_obj: Any) -> List[Dict[str, str]]:
    plain = _obj_to_plain(resp_obj)
    sources: List[Dict[str, str]] = []
    seen: set[str] = set()

    stack: List[Any] = [plain]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            ntype = str(node.get("type") or "").lower()
            if "url_citation" in ntype or ("url" in node and ("title" in node or "snippet" in node)):
                url = sanitize_tool_result_for_log(str(node.get("url") or node.get("uri") or "").strip())
                if url and url not in seen:
                    seen.add(url)
                    sources.append({
                        "url": url,
                        "title": sanitize_tool_result_for_log(str(node.get("title") or node.get("name") or "").strip()),
                        "snippet": sanitize_tool_result_for_log(str(
                            node.get("snippet") or node.get("text") or node.get("content")
                            or node.get("cited_text") or node.get("description") or ""
                        ).strip()),
                    })
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)

    return sources


def _search_key(kind: str, connection: str = "") -> str:
    """The key of the search leg's connection, read through the one resolver ('' when it cannot serve)."""
    from ouroboros.llm_routing import resolve_target
    from ouroboros.provider_models import connection_id

    try:
        return str(resolve_target(f"{connection_id(kind, connection)}::search").get("api_key") or "").strip()
    except Exception:
        return ""


def _resolve_openai_client_settings(connection: str = "") -> tuple[str, str | None, str, str]:
    """Return credentials only for official OpenAI Responses web search: the built-in key
    beside the legacy compatible base URL belongs to that endpoint, not to OpenAI."""
    from ouroboros.provider_models import legacy_openai_base

    official_key = _search_key("openai", connection)
    if official_key and (connection or not legacy_openai_base()):
        return official_key, None, "openai", "openai"
    return "", None, "openai", "openai"


def _openrouter_model(model: str) -> str:
    route = resolve_web_search_route(backend="openrouter", model=model or None)
    legs = route["legs"] + route["unavailable"]
    if not legs:
        raise ValueError(route.get("error", "Search model unavailable"))
    return legs[0]["model"]


def _anthropic_model(model: str) -> str:
    route = resolve_web_search_route(backend="anthropic", model=model or None)
    legs = route["legs"] + route["unavailable"]
    if not legs:
        raise ValueError(route.get("error", "Search model unavailable"))
    return legs[0]["model"]


def _available_web_search_backends() -> list[str]:
    return [leg["backend"] for leg in resolve_web_search_route()["legs"]]


def _web_search_unavailability() -> tuple[str, str]:
    """``(reason, detail)`` for a route with no eligible leg, from the route's own causes.

    Only a route whose every unavailable leg lacks a key is ``missing_credential``;
    a key whose SDK is not installed keeps ``package_missing``."""
    route = resolve_web_search_route()
    if route.get("error"):
        return "unsupported_selection", route["error"]
    unavailable = route["unavailable"]
    if not unavailable:
        return "missing_credential", "web_search_backend"
    reasons = dict.fromkeys("missing_credential" if leg["unavailable_reason"] == "no_credentials"
                            else leg["unavailable_reason"] for leg in unavailable)
    return "+".join(reasons), "web_search_backend: " + ", ".join(
        f"{leg['source']} {leg['unavailable_reason']}" for leg in unavailable)


def _web_search_backend_pin() -> str:
    return (runtime_setting("OUROBOROS_WEBSEARCH_BACKEND") or "").strip().lower()


def _web_search_outer_timeout_sec() -> int:
    """Cover every configured paid leg absent a tighter owner deadline."""
    from ouroboros.config import get_finalization_grace_sec, get_websearch_timeout_sec

    pinned = _web_search_backend_pin()
    if pinned == "openai":
        attempts = 2
    elif pinned in {"openrouter", "anthropic"}:
        attempts = 1
    elif pinned == "ddgs":
        attempts = 0
    else:
        backends = set(_available_web_search_backends())
        attempts = 2 * ("openai_responses" in backends)
        attempts += "openrouter_server_tool" in backends
        attempts += "anthropic_server_tool" in backends
    return max(
        600,
        int(max(2, attempts) * get_websearch_timeout_sec() + get_finalization_grace_sec()),
    )


def _emit_simple_usage(
    ctx: ToolContext,
    *,
    provider: str,
    model: str,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    usage: Dict[str, Any] | None = None,
    reported: tuple[Optional[float], bool] | None = None,
) -> None:
    if not hasattr(ctx, "pending_events"):
        return
    metadata = getattr(ctx, "task_metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}
    try:
        from ouroboros.event_usage import event_token_counts

        if reported is not None:
            cost = provider_cost_value(reported[0])
            final: Optional[bool] = bool(reported[1]) and cost is not None
            estimated = False
            event_usage = {**(usage or {}), "cost": cost, "cost_final": final, "cost_estimated": False}
        else:
            # Price the same normalized split as settlement. Host identity wins on
            # the ephemeral pricing copy; raw diagnostic facts remain unchanged.
            priced = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                      **(usage or {}), "provider": provider,
                      "resolved_model": model if "/" in str(model) else f"{provider}/{model}"}
            cost, _, _, estimated = normalize_usage_cost(priced, model=model, provider=provider, use_local=False)
            final = None
            event_usage = {**(usage or {}), **{key: priced[key] for key in
                           ("cost", "cost_estimated", "cost_final", "cost_invalid") if key in (usage or {})}}
        ctx.pending_events.append({
            "type": "llm_usage",
            "task_id": str(getattr(ctx, "task_id", "") or ""),
            "root_task_id": str(metadata.get("root_task_id") or ""),
            "parent_task_id": str(metadata.get("parent_task_id") or ""),
            "delegation_role": str(metadata.get("delegation_role") or ""),
            "provider": provider,
            "model": model,
            "api_key_type": provider,
            "model_category": "websearch",
            # #1578: an unreported counter stays null, never a measured zero.
            **event_token_counts(usage, {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}),
            "usage": event_usage,
            "cost": cost,
            "cost_estimated": estimated,
            **({"cost_final": final} if final is not None else {}),
            "source": "web_search",
            "ts": utc_now_iso(),
            "category": "task",
            "accounting_authority": "physical_attempt_ledger",
            "ledger_attempt_ids": list((usage or {}).get("ledger_attempt_ids") or []),
        })
    except Exception:
        log.debug("Failed to emit web_search fallback cost event", exc_info=True)


def _web_search_openrouter(ctx: ToolContext, query: str, model: str = "", search_context_size: str = "",
                           processing_preference: Optional[str] = None, connection: str = "") -> str:
    if _web_search_deadline_exhausted(ctx):
        return _web_search_deadline_result()
    api_key = _search_key("openrouter", connection)
    if not api_key:
        raise RuntimeError(f"OpenRouter connection {connection} is not configured" if connection
                           else "OPENROUTER_API_KEY is not configured")
    response = None
    attempt_ids: list[str] = []
    try:
        from ouroboros.llm import LLMClient, openrouter_web_search_server_tool

        active_model = _openrouter_model(model)
        if getattr(ctx, "emit_progress_fn", None):
            ctx.emit_progress_fn(f"🔍 Trying OpenRouter web search: {sanitize_tool_result_for_log(str(query or ''))[:100]}")
        with capture_attempt_ids() as attempt_ids:
            response = openrouter_web_search_server_tool(
                api_key=api_key,
                model=active_model,
                query=query,
                search_context_size=search_context_size or DEFAULT_SEARCH_CONTEXT_SIZE,
                accounting_scope=_accounting_scope(ctx, "web_search.openrouter"),
                timeout=_web_search_transport_timeout(ctx),
                processing_preference=processing_preference,
            )
        from ouroboros._usage_response import usage_from_response
        from ouroboros.llm_attempt import attach_processing_receipt

        body = _obj_to_plain(response)
        usage, reported_cost, reported_cost_final = usage_from_response(
            response, payload=body, provider="openrouter", provider_reported_cost_only=True)
        attach_processing_receipt({"provider": "openrouter", "usage_model": active_model}, usage)
        if not isinstance(usage, dict):
            usage = {}
        usage["ledger_attempt_ids"] = list(attempt_ids)
        _emit_simple_usage(
            ctx,
            provider="openrouter",
            model=active_model,
            prompt_tokens=(usage or {}).get("prompt_tokens") if isinstance(usage, dict) else None,
            completion_tokens=(usage or {}).get("completion_tokens") if isinstance(usage, dict) else None,
            usage=usage if isinstance(usage, dict) else {},
            reported=(reported_cost, reported_cost_final) if (reported_cost_final or (isinstance(usage, dict) and (usage.get("cost_invalid") or usage.get("is_byok") is True))) else None,
        )
        error = LLMClient._provider_body_error(body)
        if error is not None:
            if (typed_search_refusal(error.get("status_code", error.get("code")), error.get("code"), error.get("type"))
                    and not refusal_conflicts(body, reported_cost=reported_cost)):
                return json.dumps({"error": sanitize_tool_result_for_log(str(error.get("message") or "Search refused"))[:500],
                                   "ledger_attempt_ids": list(attempt_ids)})
            return _unknown_provider_outcome("openrouter_server_tool", attempt_ids)
        if failed_chat_completion(body):
            return _unknown_provider_outcome("openrouter_server_tool", attempt_ids)
        choices = body.get("choices") if isinstance(body, dict) else None
        if choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            text = str((message or {}).get("content") or "").strip()
        else:
            raw_msg = response.choices[0].message if getattr(response, "choices", None) else None
            text = str(getattr(raw_msg, "content", "") or "").strip()
        return json.dumps({
            "answer": text or "(no answer)",
            "answer_type": "summary",
            "sources": _extract_sources_from_response(body),
            "backend": "openrouter_server_tool",
            "model": active_model, "reported_model": getattr(response, "model", None), "ledger_attempt_ids": list(attempt_ids),
        }, ensure_ascii=False, indent=2)
    except UsageAccountingError:
        raise
    except Exception as exc:
        if response is not None:
            return _unusable_reply("openrouter_server_tool", exc, attempt_ids)
        raise _wrapped_provider_error("OpenRouter", exc) from exc


def _web_search_anthropic(ctx: ToolContext, query: str, model: str = "",
                          processing_preference: Optional[str] = None, connection: str = "") -> str:
    if _web_search_deadline_exhausted(ctx):
        return _web_search_deadline_result()
    api_key = _search_key("anthropic", connection)
    if not api_key:
        raise RuntimeError(f"Anthropic connection {connection} is not configured" if connection
                           else "ANTHROPIC_API_KEY is not configured")
    response = None
    attempt_ids: list[str] = []
    try:
        import anthropic  # noqa: F401 — the SDK's own import failure precedes any attempt claim
        from ouroboros.llm import anthropic_web_search_server_tool

        active_model = _anthropic_model(model)
        if getattr(ctx, "emit_progress_fn", None):
            ctx.emit_progress_fn(f"🔍 Trying Anthropic web search: {sanitize_tool_result_for_log(str(query or ''))[:100]}")
        with capture_attempt_ids() as attempt_ids:
            response = anthropic_web_search_server_tool(
                api_key=api_key,
                model=active_model,
                query=query,
                accounting_scope=_accounting_scope(ctx, "web_search.anthropic"),
                timeout=_web_search_transport_timeout(ctx),
                processing_preference=processing_preference,
            )
        blocks = _obj_to_plain(getattr(response, "content", []) or [])
        text_parts: list[str] = []
        if isinstance(blocks, list):
            for block in blocks:
                if isinstance(block, dict) and str(block.get("type") or "") == "text":
                    text_parts.append(str(block.get("text") or ""))
        from ouroboros._usage_response import usage_from_response

        raw_usage = _obj_to_plain(getattr(response, "usage", None))
        usage, reported_cost, reported_cost_final = usage_from_response(response)
        usage.update(cost=reported_cost, cost_final=reported_cost_final,
                     cost_estimated=reported_cost is not None and not reported_cost_final)
        from ouroboros.llm_attempt import attach_processing_receipt

        attach_processing_receipt({"provider": "anthropic", "usage_model": f"anthropic/{active_model}"}, usage)
        usage["ledger_attempt_ids"] = list(attempt_ids)
        from ouroboros.event_usage import REPORTED_TOKENS_KEY, anthropic_token_counts

        usage[REPORTED_TOKENS_KEY] = anthropic_token_counts(raw_usage)  # preserve partial diagnostic totals (#1578)
        _emit_simple_usage(
            ctx,
            provider="anthropic",
            model=active_model,
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            usage=usage if isinstance(usage, dict) else {},
        )
        return json.dumps({
            "answer": "".join(text_parts).strip() or "(no answer)",
            "answer_type": "summary",
            "sources": _extract_sources_from_response(response),
            "backend": "anthropic_server_tool",
            "model": active_model, "reported_model": getattr(response, "model", None), "ledger_attempt_ids": list(attempt_ids),
        }, ensure_ascii=False, indent=2)
    except UsageAccountingError:
        raise
    except Exception as exc:
        if response is not None:
            return _unusable_reply("anthropic_server_tool", exc, attempt_ids)
        raise _wrapped_provider_error("Anthropic", exc) from exc


def _web_search_ddgs(query: str, *, _max_attempts: int = 3) -> str:
    # ddgs is an unofficial scraper with no SLA: it raises a RatelimitException
    # under sustained load. Retry a few times with backoff on transient rate-limit/
    # timeout errors so a full benchmark run (many sequential searches) survives.
    last_exc: Exception | None = None
    for attempt in range(max(1, _max_attempts)):
        try:
            from ddgs import DDGS

            with DDGS() as ddgs_client:
                results = list(ddgs_client.text(query, max_results=10))
            sources = [{
                "url": sanitize_tool_result_for_log(str(item.get("href") or item.get("url") or "")),
                "title": sanitize_tool_result_for_log(str(item.get("title") or "")),
                "snippet": sanitize_tool_result_for_log(str(item.get("body") or item.get("snippet") or "")),
            } for item in results]
            answer = "\n".join(
                f"- {item['title']}: {item['snippet']} ({item['url']})"
                for item in sources
                if item["url"] or item["snippet"]
            )
            return json.dumps({
                "answer": answer or "(no answer)",
                "answer_type": "summary",
                "sources": sources,
                "backend": "ddgs",
            }, ensure_ascii=False, indent=2)
        except Exception as exc:
            last_exc = exc
            name = type(exc).__name__.casefold()
            msg = str(exc).casefold()
            transient = ("ratelimit" in name or "ratelimit" in msg or "429" in msg
                         or "202" in msg or "timeout" in name)
            if transient and attempt + 1 < _max_attempts:
                time.sleep(1.5 * (attempt + 1))
                continue
            break
    detail = sanitize_tool_result_for_log(str(last_exc))[:500]
    raise RuntimeError(f"DDGS web search failed ({type(last_exc).__name__}): {detail}") from last_exc


def _is_timeout_error(exc: Exception) -> bool:
    """Typed timeout classifier across the installed HTTP/SDK transports."""
    if isinstance(exc, TimeoutError):
        return True
    # Keep the OpenAI timeout contract available when the optional SDK class
    # cannot be imported in the caller's environment (and for compatible SDK
    # wrappers that preserve the public exception type in their MRO).
    if any(cls.__name__ == "APITimeoutError" for cls in type(exc).__mro__):
        return True
    try:
        import httpx

        if isinstance(exc, httpx.TimeoutException):
            return True
    except Exception:
        pass
    try:
        from openai import APITimeoutError

        return isinstance(exc, APITimeoutError)
    except Exception:
        return False


def _provider_status_code(exc: Exception) -> int | None:
    value = getattr(exc, "status_code", None)
    if not isinstance(value, int):
        value = getattr(getattr(exc, "response", None), "status_code", None)
    return value if isinstance(value, int) else None


def _stream_failure_error(event_type: str, error: dict, response: dict) -> RuntimeError:
    """Retain the event's native error fields, including any reported HTTP status."""
    detail = sanitize_tool_result_for_log(str(error.get("message") or "no detail"))[:300]
    exc = RuntimeError(f"OpenAI web search {event_type}: {detail}")
    exc.body = response
    for obj in (error, response):
        for field in ("status_code", "http_status", "status", "code"):
            value = obj.get(field)
            try:
                status = int(value)
            except (TypeError, ValueError):
                continue
            if 100 <= status <= 599:
                setattr(exc, "status_code", status)
                return exc
    return exc


def _responses_search_candidate(ctx, query: str, model: str, options: dict):
    """One complete Responses body supplies capture, reservation and actual send."""
    from ouroboros.llm_attempt import (
        _attempt_request, _candidate_before_dispatch, _finalized_physical_candidate,
        apply_processing_preference,
    )
    target = {"provider": "openai", "resolved_model": model, "base_url": options["base_url"],
              "usage_model": model if "/" in model else f"openai/{model}",
              "processing_preference": options["preference"], "requested_reasoning_effort": options["effort"]}
    payload = {"model": model,
               "tools": [{"type": "web_search", "search_context_size": options["search_context_size"]}],
               "reasoning": {"effort": options["effort"]}, "tool_choice": "auto", "input": query,
               "stream": True}
    apply_processing_preference(target, payload)
    if options.get("submission") == "standard":
        payload["service_tier"] = "default"
    candidate = _finalized_physical_candidate(target, payload, "responses")
    scope = _accounting_scope(ctx, "web_search.openai_responses")
    request = replace(_attempt_request(target, candidate),
        max_completion_tokens=8192,
        drive_root=scope.drive_root,
        task_id=scope.task_id,
        root_task_id=scope.root_task_id,
        parent_task_id=scope.parent_task_id,
        category=scope.category,
        source=scope.source,
    )
    return target, candidate, request, _candidate_before_dispatch(candidate, request)


def _web_search_openai(
    ctx: ToolContext,
    query: str,
    model: str = "",
    search_context_size: str = "",
    reasoning_effort: str = "",
    _attempt: int = 0,
    _processing_preference: Optional[str] = None,
    _processing_submission: Optional[str] = None,
    connection: str = "",
) -> str:
    from ouroboros.model_slots import resolve_processing_preference

    preference = resolve_processing_preference("websearch", override=_processing_preference)
    if _web_search_deadline_exhausted(ctx):
        return _web_search_deadline_result()
    def _fallbacks(previous_errors=None):
        return json.dumps({"error": "; ".join(previous_errors or ["Official OpenAI search is unavailable"]),
                           "backend": "openai_responses", "ledger_attempt_ids": attempt_ids})
    attempt_ids = []
    api_key, base_url, provider, _api_key_type = _resolve_openai_client_settings(*((connection,) if connection else ()))
    if not api_key:
        return _fallbacks()
    active_model = model or runtime_setting("OUROBOROS_WEBSEARCH_MODEL", DEFAULT_SEARCH_MODEL)
    active_context = search_context_size or DEFAULT_SEARCH_CONTEXT_SIZE
    active_effort = reasoning_effort or DEFAULT_REASONING_EFFORT
    reservation = None
    dispatched = False
    send_started = False
    stream = None
    refused_before_work = work_seen = False
    terminal = False
    terminal_response = None
    failure_usage = None
    manifest = None
    try:
        from ouroboros._usage_response import processing_receipt, usage_from_response
        from ouroboros.config import get_finalization_grace_sec
        from ouroboros.net_transport import web_search_openai_client
        transport_timeout = _web_search_transport_timeout(ctx)
        # Explicit per-attempt transport bound; the outer ToolEntry covers the
        # configured paid cascade rather than acting as the socket timeout.
        client = web_search_openai_client(
            api_key=api_key,
            base_url=base_url,
            timeout=transport_timeout,
        )
        target, candidate, request, before_dispatch = _responses_search_candidate(ctx, query, active_model, {
            "base_url": base_url, "preference": preference, "submission": _processing_submission,
            "search_context_size": active_context, "effort": active_effort})
        reservation = reserve_attempt(request)
        attempt_ids.append(reservation.attempt_id)
        if _web_search_deadline_exhausted(ctx):
            release_attempt(reservation, "deadline_exhausted_before_dispatch")
            reservation = None
            return _web_search_deadline_result()
        manifest = before_dispatch(reservation)
        mark_dispatched(reservation, candidate_manifest_ref=manifest)
        dispatched = True
        if _attempt == 0:
            # An attempt, not evidence that a search ran: that is the stream's own web_search_call below.
            _search_progress(ctx, f"🔍 Trying OpenAI web search: {sanitize_tool_result_for_log(str(query or ''))[:100]}")
        try:
            send_started = True
            stream = client.responses.create(**candidate)
        except Exception as error:
            from ouroboros.llm_attempt import processing_refusal

            refusal = processing_refusal(target, candidate, error)
            if refusal is not error:
                raise refusal from error
            if is_processing_refusal(error):
                raise
            terminal_response = refusal_failure_payload(error)
            work_seen = refusal_conflicts(error)
            if work_seen:
                raise
            native = terminal_response.get("error", terminal_response) if isinstance(terminal_response, dict) else {}
            if isinstance(native, dict):
                refused_before_work = typed_search_refusal(_provider_status_code(error), native.get("code"), native.get("type"))
            raise
        text_parts: list[str] = []
        usage: dict = {}
        sources: List[Dict[str, str]] = []
        progress_sent = False
        reported_cost, reported_cost_final = None, False

        for event in stream:
            etype = getattr(event, "type", "")

            if etype in ("response.failed", "error", "response.incomplete"):
                resp_obj = getattr(event, "response", None)
                received = resp_obj if resp_obj is not None else event
                body = _obj_to_plain(received)
                terminal_response = body if isinstance(body, dict) else {}
                terminal = etype != "error" and resp_obj is not None and isinstance(body, dict)
                err = terminal_response.get("error") or _obj_to_plain(getattr(event, "error", None)) or terminal_response
                native = err if isinstance(err, dict) else {}
                failure = _stream_failure_error(etype, native, terminal_response)
                failure_usage = usage_from_response(received, payload=terminal_response, provider="openai", provider_reported_cost_only=True)
                if (terminal and etype == "response.failed" and not work_seen
                        and not refusal_conflicts(failure, reported_cost=failure_usage[1])):
                    refused_before_work = typed_search_refusal(_provider_status_code(failure), native.get("code"), native.get("type"))
                raise failure

            # Web search lifecycle — emit progress so the user sees activity
            if etype in (
                "response.web_search_call.in_progress",
                "response.web_search_call.searching",
            ) and not progress_sent:
                if hasattr(ctx, "emit_progress_fn") and ctx.emit_progress_fn:
                    try:
                        safe_query = sanitize_tool_result_for_log(str(query or ""))[:100]
                        ctx.emit_progress_fn(f"🔍 Searching: {safe_query}")
                    except Exception:
                        pass
                progress_sent = True

            # Accumulate text deltas
            elif etype == "response.output_text.delta":
                delta = getattr(event, "delta", "")
                if delta:
                    text_parts.append(delta)

            # Final event — extract usage for cost tracking
            elif etype == "response.completed":
                resp_obj = getattr(event, "response", None)
                terminal = resp_obj is not None
                if terminal:
                    terminal_response = resp_obj
                    usage, reported_cost, reported_cost_final = usage_from_response(resp_obj)
                    receipt = processing_receipt("openai", usage,
                        requested=request.processing_preference, submitted_native=request.submitted_processing_mode)
                    if receipt is not None:
                        usage["processing"] = receipt
                    sources = _extract_sources_from_response(resp_obj)
                break
            if etype not in ("response.created", "response.queued", "response.in_progress"):
                work_seen = True

        text = "".join(text_parts)
        usage["ledger_attempt_ids"] = [reservation.attempt_id]
        try:
            if terminal:
                settle_attempt(reservation, usage, cost_usd=reported_cost,
                               cost_final=reported_cost_final)
            else:
                from ouroboros.llm_stream import IncompleteProviderStream
                from ouroboros.usage_accounting import _retain_physical_failure

                # The read ended without terminal framing: this receive path is over,
                # its outcome unknown — the same retained fact a raising send leaves.
                incomplete = IncompleteProviderStream("Responses stream ended without response.completed")
                _retain_physical_failure(reservation, exc=incomplete)
                mark_unresolved(reservation, str(incomplete))
            dispatched = False
        except Exception as exc:
            # Preserve an already-paid result; unresolved retains its upper bound.
            log.exception("Failed to settle OpenAI Responses search attempt")
            try:
                mark_unresolved(reservation, f"settlement_write_failed:{type(exc).__name__}")
                dispatched = False
            except Exception:
                log.exception("Failed to mark Responses settlement unresolved")

        if not terminal:
            return _unknown_provider_outcome("openai_responses", attempt_ids)

        usage.update(cost=reported_cost, cost_final=reported_cost_final,
                     cost_estimated=reported_cost is not None and not reported_cost_final)
        _emit_simple_usage(ctx, provider=provider, model=active_model, usage=usage)

        if text.strip() or sources:
            return json.dumps({"answer": text or "(no answer)", "answer_type": "summary", "sources": sources, "backend": "openai_responses", "model": active_model, "reported_model": getattr(resp_obj, "model", None), "ledger_attempt_ids": attempt_ids}, ensure_ascii=False, indent=2)
    except Exception as e:
        proven_not_started = False
        processing_refused = False
        if dispatched and stream is None and is_processing_refusal(e):
            from ouroboros.usage_accounting import _terminalize_failed_attempt

            try:
                state = _terminalize_failed_attempt(reservation, e)
            except Exception:
                log.exception("Failed to record the processing refusal")
                return _unknown_provider_outcome("openai_responses", attempt_ids)
            if state != "settled" or getattr(e, "processing_refusal_conflict", False):
                return _unknown_provider_outcome("openai_responses", attempt_ids)
            dispatched = False
            processing_refused = refused_before_work = True
        elif dispatched and stream is None and not work_seen:
            proven_not_started = release_pre_dispatch_attempt(reservation, e)
            dispatched = not proven_not_started
        was_dispatched = send_started and not proven_not_started
        if reservation is not None and dispatched:
            from ouroboros.usage_accounting import _retain_physical_failure

            if terminal_response is None:  # SDK iterators can raise with a received error envelope.
                terminal_response = refusal_failure_payload(e)
            _retain_physical_failure(reservation, exc=e)  # this send's receive path ended raising
            try:
                usage, cost, final = search_failure_usage(e, terminal_response, failure_usage, work_seen=work_seen)
                if terminal or refused_before_work or cost is not None:
                    settle_attempt(reservation, usage, cost_usd=cost, cost_final=final)
                else:
                    mark_unresolved(reservation, f"{type(e).__name__}: {e}")
            except Exception:
                log.exception("Failed to record OpenAI Responses search failure")
        if reservation is not None and (not send_started or proven_not_started):
            from ouroboros.usage_accounting import _pre_dispatch_failure

            failure = _pre_dispatch_failure(reservation, request, e, candidate_manifest_ref=manifest)
            if isinstance(e, UsageAccountingError) or failure.physical_attempt_capture.state != "released":
                raise failure from e
        if isinstance(e, UsageAccountingError):
            raise
        detail = sanitize_tool_result_for_log(str(e))[:500]
        status = _provider_status_code(e)
        if was_dispatched and not refused_before_work:
            if terminal:
                return json.dumps({"error": detail, "backend": "openai_responses",
                                   "reason_code": "provider_response_failed", "ledger_attempt_ids": attempt_ids})
            return _unknown_provider_outcome("openai_responses", attempt_ids)
        retryable_refusal = refused_before_work and status in (429, 503, 529)
        if _attempt == 0 and (
            (_is_timeout_error(e) and not was_dispatched) or retryable_refusal or processing_refused
        ):
            from ouroboros.deadline_utils import deadline_remaining_sec, has_deadline

            if has_deadline(ctx) and deadline_remaining_sec(ctx) <= max(
                1.0, float(get_finalization_grace_sec())
            ):
                return _fallbacks([f"OpenAI web search timed out before a safe retry: {detail}"])
            log.debug("web_search OpenAI safe terminal/pre-dispatch retry")
            return _web_search_openai(
                ctx, query, model=model, search_context_size=search_context_size,
                reasoning_effort=reasoning_effort, _attempt=1,
                _processing_preference=preference,
                _processing_submission="standard" if processing_refused else _processing_submission,
                **({"connection": connection} if connection else {}),
            )
        return _fallbacks([f"OpenAI web search failed ({type(e).__name__}): {detail}"])
    # An empty completed result is a soft failure. Leave this backend's
    # cleanup/capture scope before the cascade so another backend's exception
    # cannot release this paid attempt or return its physical claim.
    return _fallbacks(["OpenAI web search returned no answer and no sources"])


def _web_search(ctx: ToolContext, query: str, model: str = "", search_context_size: str = "",
                reasoning_effort: str = "") -> str:
    from ouroboros.model_slots import resolve_processing_preference

    route = resolve_web_search_route(model=model or None)
    tried = []
    preference = resolve_processing_preference("websearch")
    result = {"error": route.get("error") or f"web_search unavailable: source {route['source']} has no configured search backend that succeeded. Configure a search API key or install optional ddgs.",
              "backend": route["source"]}
    # Auto tries eligible routes; a pinned source always reaches its own backend,
    # which reports its own missing credential or accounting refusal.
    for leg in route["legs"] + ([] if route["source"] == "auto" else route["unavailable"]):
        if _web_search_deadline_exhausted(ctx):
            result = json.loads(_web_search_deadline_result())
            break
        if tried:  # only a typed failure reaches another leg; say so before it is tried
            _search_progress(ctx, f"↪ Trying {_SOURCE_LABELS[leg['source']]} after {_SOURCE_LABELS[tried[-1]['source']]} "
                                  "web search failed; details in Logs")
        try:
            with capture_attempt_ids() as ids:
                # The selection's named key travels with its leg; other legs use the built-in key.
                named = {"connection": leg["connection"]} if leg.get("connection") else {}
                if leg["source"] == "openai":
                    raw = _web_search_openai(ctx, query, model=leg["model"], search_context_size=search_context_size,
                                             reasoning_effort=reasoning_effort, _processing_preference=preference, **named)
                elif leg["source"] == "openrouter":
                    raw = _web_search_openrouter(ctx, query, model=leg["model"], search_context_size=search_context_size,
                                                 processing_preference=preference, **named)
                elif leg["source"] == "anthropic":
                    raw = _web_search_anthropic(ctx, query, model="anthropic::" + leg["model"], processing_preference=preference,
                                                **named)
                else:
                    raw = _web_search_ddgs(query)
            result = json.loads(raw)
        except UsageAccountingError:
            raise
        except Exception as exc:
            result = (json.loads(_unknown_provider_outcome(leg["backend"])) if _provider_outcome_is_unknown(exc)
                      else {"error": sanitize_tool_result_for_log(str(exc))[:500]})
            capture = _capture_on_chain(exc)
            if capture and getattr(capture, "attempt_id", None):
                ids.append(capture.attempt_id)
            ids.extend(getattr(exc, "ledger_attempt_ids", []) or [])
        # A pinned source's failure is reported as that source; legs_tried names the backend.
        pinned_failure = route["source"] != "auto" and "error" in result and result.get("reason_code") is None
        result.update(backend=route["source"] if pinned_failure else leg["backend"], model=leg["model"])
        tried.append({**leg, "outcome": result.get("reason_code") or ("failed" if "error" in result else "succeeded"),
                      "ledger_attempt_ids": list(dict.fromkeys([*ids, *result.get("ledger_attempt_ids", [])])),
                      **({"error": result["error"]} if "error" in result else {})})
        if "error" not in result or result.get("reason_code") in {"provider_outcome_unknown", "provider_response_failed", "deadline_exhausted"}:
            break
    last = _SOURCE_LABELS.get(tried[-1]["source"], "") if tried else ""
    if "error" not in result and len(tried) > 1:
        # A summary names who answered; it is no proof that a provider search ran or was billed.
        _search_progress(ctx, f"🔍 Answer from {last} after {len(tried) - 1} failed source{'s' if len(tried) > 2 else ''}")
    elif result.get("reason_code") == "provider_outcome_unknown":
        _search_progress(ctx, f"⚠️ Web search outcome unknown ({last}); no further attempt or fallback was sent")
    elif result.get("reason_code") == "deadline_exhausted":
        _search_progress(ctx, "⚠️ Web search stopped: the owner deadline leaves no dispatch window")
    elif "error" in result and tried:
        # The exception text stays in the result and Logs, never in the owner's row.
        _search_progress(ctx, f"⚠️ Web search failed ({last}); no source answered; details in Logs")
    text = json.dumps({**result, "route": route, "legs_tried": tried,
                       "backend_errors": [leg["error"] for leg in tried if "error" in leg]}, ensure_ascii=False, indent=2)
    if "error" in result:
        from ouroboros.tools.tool_result import ToolResult, _publish_tool_result

        # The cascade owns this failure object. An unknown provider outcome
        # keeps its ledger/custody and never acquires a completion fact here.
        return _publish_tool_result(ctx, ToolResult(status="error", code="TOOL_ERROR", text=text))
    return text


_SOURCE_LABELS = {"openai": "OpenAI", "openrouter": "OpenRouter", "anthropic": "Anthropic", "ddgs": "DDGS"}


def _search_progress(ctx: ToolContext, text: str) -> None:
    if getattr(ctx, "emit_progress_fn", None):
        ctx.emit_progress_fn(text)


def get_tools() -> List[ToolEntry]:
    return [
        ToolEntry("web_search", {
            "name": "web_search",
            "description": (
                (
                'Search with the configured Source and Model. Returns a summary lead with sources; open them with '
                'browse_page to verify load-bearing facts. Auto uses eligible built-in routes; a named source is '
                'strict. A model override keeps that source selection; an empty model uses saved/provider defaults. '
                'Split compound questions into focused searches. Skills, MCP and browser tools remain separate choices.'
            )
            ),
            "parameters": {"type": "object", "properties": {
                "query": {"type": "string", "description": "A single focused search query (split compound asks into separate calls)."},
                "model": {"type": "string", "description": "Search model override; native id or routed source::model. Must agree with a pinned Source."},
                "search_context_size": {"type": "string", "enum": ["low", "medium", "high"],
                                        "description": f"How much context to fetch (default: {DEFAULT_SEARCH_CONTEXT_SIZE})"},
                "reasoning_effort": {"type": "string", "enum": ["low", "medium", "high"],
                                     "description": f"Reasoning effort (default: {DEFAULT_REASONING_EFFORT})"},
            }, "required": ["query"]},
        }, _web_search, timeout_sec=_web_search_outer_timeout_sec()),
    ]
