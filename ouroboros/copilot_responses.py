"""Copilot Responses codec at the HTTP client boundary, independent of socket routing.

Canonical history stays Chat-shaped. This leaf translates the existing Copilot
Responses dialect and retains separately labelled HTTP observations; proxy/TLS,
authentication, redirects and connection pools remain owned by httpx.
Invalid calls reject; length text survives without calls, usage stays nullable,
and HTTP errors retain metadata. Typed rejection may fall back but never retries;
unknown outcomes never authorize another send.
"""
from __future__ import annotations
import contextlib
import contextvars
import json
import re
from typing import Any, Dict, Iterator, Optional, Tuple
from ouroboros._usage_response import provider_usage_fields
from ouroboros.llm_stream import IncompleteProviderStream, RejectedProviderStream, _tool_call_problem


class CopilotRejectedResponse(RejectedProviderStream):
    """A received Responses terminal that must not become a Chat answer."""

    def __init__(self, body: Any, detail: str, *, terminal_facts: Optional[Dict[str, Any]] = None):
        super().__init__(detail, usage=_copilot_response_usage(body))
        self.body = body
        # Every received rejection carries a producer-owned typed cause by default.
        self.terminal_facts = dict(terminal_facts or {}) or _rejected_terminal_facts(None, detail)


def _rejected_terminal_facts(
    body: Any, detail: str, *, refusal_parts: Tuple[str, ...] = (),
) -> Dict[str, Any]:
    from ouroboros.utils import truncate_within_limit

    if refusal_parts:
        text = " ".join(str(part) for part in refusal_parts if str(part or "").strip()).strip()
        if text:
            return {"response_refusal": truncate_within_limit(text, 600)}
        return {"response_finish_reason": "refusal"}
    if not isinstance(body, dict):
        return {"provider_error": {"kind": "provider_error", "code": "responses_rejected", "message": truncate_within_limit(detail, 400)}}
    status = str(body.get("status") or "").strip()
    err = body.get("error") if isinstance(body.get("error"), dict) else None
    if status in {"failed", "cancelled"} or err or body.get("error"):
        code = str((err or {}).get("code") or status or "responses_failed").strip()
        msg = str((err or {}).get("message") or (body.get("error") if isinstance(body.get("error"), str) else "") or detail).strip()
        return {
            "response_finish_reason": status or "error",
            "provider_error": {"kind": "provider_error", "code": code, "message": truncate_within_limit(msg, 400)},
        }
    details = body.get("incomplete_details") if isinstance(body.get("incomplete_details"), dict) else None
    if status == "incomplete" and details and str(details.get("reason") or "").strip():
        return {"response_finish_reason": str(details["reason"]).strip()}
    return {"provider_error": {"kind": "provider_error", "code": "responses_rejected", "message": truncate_within_limit(detail, 400)}}


class CopilotPendingResponse(IncompleteProviderStream):
    """A received body without a terminal generation witness; never resend it."""

    def __init__(self, body: Any):
        super().__init__("Copilot Responses body has no terminal status")
        self.body = body


def copilot_response_failure(error: BaseException) -> Optional[BaseException]:
    """Recover only our typed result from the SDK's explicit transport wrapper.

    Restore the protocol fact inside the physical send before accounting/retry.
    Connection/read errors keep SDK classification and received native claims.
    """
    seen, wrapper = set(), error
    while isinstance(error, BaseException) and id(error) not in seen:
        if isinstance(getattr(error, "provider_claims", None), dict):
            wrapper.provider_claims = error.provider_claims
        if isinstance(error, (CopilotRejectedResponse, CopilotPendingResponse)):
            return error
        seen.add(id(error))
        error = error.__cause__
    return None


def _copilot_response_usage(body: Any) -> Dict[str, Any]:
    """Translate counters without filling absent observations with measured zeros."""
    usage = body.get("usage") if isinstance(body, dict) else None
    usage = dict(usage) if isinstance(usage, dict) else {}
    for native, chat in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens"),
                         ("input_tokens_details", "prompt_tokens_details"),
                         ("output_tokens_details", "completion_tokens_details")):
        if native in usage:
            usage[chat] = usage.pop(native)
    # A complete rejection still settles a known response, with unknown money.
    # Existing failure accounting accepts nonempty nullable counter projections.
    usage.setdefault("prompt_tokens", None)
    usage.setdefault("completion_tokens", None)
    return usage


_COPILOT_RESPONSES_MODEL_PREFIXES = ("gpt-5.3", "gpt-5.4", "gpt-5.5", "gpt-5.6", "gpt-6", "mai-code")
_AZURE_RESPONSES_MODEL_PREFIXES = ("gpt-5.3", "gpt-5.4", "gpt-5.5", "gpt-5.6", "gpt-6")
_COPILOT_EFFORT_MAP = {
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
    "ultra": "xhigh",
}


def _copilot_uses_responses_api(model: str) -> bool:
    m = str(model or "").strip().lower()
    return m.startswith(_COPILOT_RESPONSES_MODEL_PREFIXES)


def _copilot_chat_to_responses_payload(payload: Dict[str, Any], *, is_copilot: bool = True) -> Dict[str, Any]:
    import json

    model = str(payload.get("model") or "")
    out: Dict[str, Any] = {"model": model}
    input_items = []
    cache_boundaries = 0
    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        from ouroboros.copilot_native_custody import COPILOT_WIRE_KEY
        if msg.get("role") == "assistant" and COPILOT_WIRE_KEY in msg:
            input_items.extend(msg[COPILOT_WIRE_KEY])
            continue
        role = str(msg.get("role") or "user")
        raw_content = msg.get("content")
        content_val: Any = ""
        if isinstance(raw_content, str):
            content_val = raw_content
        elif isinstance(raw_content, list):
            has_image = any(isinstance(b, dict) and b.get("type") == "image_url" for b in raw_content)
            stable_system = is_copilot and role == "system" and any(
                isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip()
                and isinstance(b.get("cache_control"), dict) for b in raw_content)
            if not has_image and not stable_system:
                content_val = "".join(
                    b if isinstance(b, str) else str(b.get("text") or "")
                    for b in raw_content
                    if isinstance(b, (str, dict))
                )
            else:
                blocks = []
                text_type = "output_text" if role == "assistant" else "input_text"
                for b in raw_content:
                    if isinstance(b, str):
                        blocks.append({"type": text_type, "text": b})
                    elif isinstance(b, dict):
                        btype = b.get("type")
                        if btype == "text" or not has_image:
                            block = {"type": text_type, "text": str(b.get("text") or "")}
                            # Dated Copilot input_text support; leave implicit lookup on.
                            # Preserve only stable system boundaries, at most three in
                            # implicit mode. TTL/key/tool/rolling semantics are not mapped.
                            if (is_copilot and role == "system" and btype == "text" and block["text"].strip()
                                    and isinstance(b.get("cache_control"), dict) and cache_boundaries < 3):
                                block["prompt_cache_breakpoint"] = {"mode": "explicit"}
                                cache_boundaries += 1
                            blocks.append(block)
                        elif btype == "image_url":
                            img = b.get("image_url")
                            url_str = img.get("url") if isinstance(img, dict) else str(img or "")
                            if url_str:
                                blocks.append({"type": "input_image", "image_url": url_str,
                                               **({"detail": img["detail"]} if isinstance(img, dict) and "detail" in img else {})})
                content_val = blocks
        if role in ("system", "developer", "user"):
            input_items.append({"role": role, "content": content_val})
        elif role == "assistant":
            if content_val:
                input_items.append({"role": "assistant", "content": content_val})
            for idx, tc in enumerate(msg.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                input_items.append({
                    "type": "function_call",
                    "call_id": str(tc.get("id") or f"call_{idx}"),
                    "name": str(fn.get("name") or ""),
                    "arguments": fn["arguments"] if isinstance(fn.get("arguments"), str) else "{}",
                })
        elif role == "tool":
            out_str = content_val if isinstance(content_val, str) else json.dumps(content_val)
            input_items.append({
                "type": "function_call_output",
                "call_id": str(msg.get("tool_call_id") or "call_0"),
                "output": out_str,
            })
    out["input"] = input_items

    raw_tools = payload.get("tools")
    if isinstance(raw_tools, list) and raw_tools:
        resp_tools = []
        for t in raw_tools:
            if not isinstance(t, dict):
                continue
            if t.get("type") == "function" and isinstance(t.get("function"), dict):
                fn = t["function"]
                resp_tools.append({
                    "type": "function",
                    "name": str(fn.get("name") or ""),
                    "description": str(fn.get("description") or ""),
                    "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
                    "strict": bool(fn.get("strict", False)),
                })
            else:
                resp_tools.append(t)
        if resp_tools:
            out["tools"] = resp_tools

    tc = payload.get("tool_choice")
    if isinstance(tc, dict) and tc.get("type") == "function" and isinstance(tc.get("function"), dict):
        out["tool_choice"] = {"type": "function", "name": str(tc["function"].get("name") or "")}
    elif tc is not None:
        out["tool_choice"] = tc

    max_tok = payload.get("max_completion_tokens") or payload.get("max_tokens")
    if isinstance(max_tok, int) and max_tok > 0:
        out["max_output_tokens"] = max(16, max_tok)

    eff = payload.get("reasoning_effort")
    if not eff and isinstance(payload.get("reasoning"), dict):
        eff = payload["reasoning"].get("effort")
    norm_eff = str(eff or "").strip().lower()
    mapped_eff = _COPILOT_EFFORT_MAP.get(norm_eff) if is_copilot else (norm_eff or None)
    if mapped_eff:
        out["reasoning"] = {"effort": mapped_eff}

    if payload.get("stream"):
        out["stream"] = True

    if payload.get("temperature") is not None:
        out["temperature"] = payload["temperature"]
    if not is_copilot and isinstance(payload.get("prompt_cache_key"), str) and payload["prompt_cache_key"]:
        out["prompt_cache_key"] = payload["prompt_cache_key"]

    rf = payload.get("response_format")
    if isinstance(rf, dict) and rf.get("type"):
        if rf["type"] == "json_object":
            out["text"] = {"format": {"type": "json_object"}}
        elif rf["type"] == "json_schema" and isinstance(rf.get("json_schema"), dict):
            js = rf["json_schema"]
            out["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": str(js.get("name") or "response"),
                    "schema": js.get("schema") or {},
                    "strict": bool(js.get("strict", False)),
                }
            }
            if isinstance(js.get("description"), str):
                out["text"]["format"]["description"] = js["description"]
    return out


def _copilot_responses_to_chat_completion(rjson: Dict[str, Any], requested_model: str) -> Dict[str, Any]:
    import time

    if not isinstance(rjson, dict):
        raise CopilotRejectedResponse(rjson, "Copilot Responses body is not an object")
    status = rjson.get("status")
    if status is not None and not isinstance(status, str):
        raise CopilotRejectedResponse(rjson, "Copilot Responses status is not a string")
    if status in {"failed", "cancelled"} or rjson.get("error"):
        detail = "Copilot Responses generation did not complete successfully"
        raise CopilotRejectedResponse(rjson, detail, terminal_facts=_rejected_terminal_facts(rjson, detail))
    if status not in {"completed", "incomplete"}:
        raise CopilotPendingResponse(rjson)
    details = rjson.get("incomplete_details")
    exhausted = status == "incomplete" and isinstance(details, dict) and details.get("reason") == "max_output_tokens"
    if status == "incomplete" and not exhausted:
        detail = "Copilot Responses generation is incomplete"
        raise CopilotRejectedResponse(rjson, detail, terminal_facts=_rejected_terminal_facts(rjson, detail))
    text_parts = []
    refusal_parts = []
    reasoning_parts = []
    tool_calls = []
    output = rjson.get("output")
    if output is not None and not isinstance(output, list):
        raise CopilotRejectedResponse(rjson, "Copilot Responses output is not an array")
    for idx, item in enumerate(output or []):
        if not isinstance(item, dict):
            raise CopilotRejectedResponse(rjson, "Copilot Responses output item is not an object")
        itype = item.get("type")
        if itype is not None and not isinstance(itype, str):
            raise CopilotRejectedResponse(rjson, "Copilot Responses output type is not a string")
        if not exhausted and itype in {"message", "function_call"} and item.get("status") not in (None, "completed"):
            raise CopilotRejectedResponse(rjson, "Copilot Responses output item is not complete")
        if itype == "message":
            content = item.get("content")
            if content is not None and not isinstance(content, list):
                raise CopilotRejectedResponse(rjson, "Copilot Responses message content is not an array")
            for c in content or []:
                if not isinstance(c, dict):
                    raise CopilotRejectedResponse(rjson, "Copilot Responses content part is not an object")
                if c.get("type") is not None and not isinstance(c["type"], str):
                    raise CopilotRejectedResponse(rjson, "Copilot Responses content type is not a string")
                if c.get("type") in ("output_text", "text"):
                    if c.get("text") is not None and not isinstance(c["text"], str):
                        raise CopilotRejectedResponse(rjson, "Copilot Responses text is not a string")
                    text_parts.append(str(c.get("text") or ""))
                elif c.get("type") == "refusal":
                    refusal = str(c.get("refusal") or "")
                    refusal_parts.append(refusal)
        elif itype == "function_call" and not exhausted:
            call = {
                "id": item.get("call_id"),
                "type": "function",
                "function": {
                    "name": item.get("name"),
                    "arguments": item.get("arguments"),
                },
            }
            # Native item id is not the call/result correlation key. Preserve
            # observed strings (including empty arguments); shared execution owns
            # JSON validation and its existing empty-string no-argument policy.
            problem = _tool_call_problem(call)
            if problem:
                raise CopilotRejectedResponse(rjson, f"Copilot Responses function call {problem}")
            tool_calls.append(call)
        elif itype == "reasoning":
            summary = item.get("summary")
            if summary is not None and not isinstance(summary, list):
                raise CopilotRejectedResponse(rjson, "Copilot Responses reasoning summary is not an array")
            for s in summary or []:
                if not isinstance(s, dict):
                    raise CopilotRejectedResponse(rjson, "Copilot Responses summary part is not an object")
                if s.get("text") is not None and not isinstance(s["text"], str):
                    raise CopilotRejectedResponse(rjson, "Copilot Responses summary text is not a string")
                if s.get("text"):
                    reasoning_parts.append(str(s["text"]))

    content_text = "".join(text_parts) if text_parts else None
    if content_text is None and not tool_calls:
        content_text = ""
    message: Dict[str, Any] = {"role": "assistant", "content": content_text}
    if refusal_parts:
        # Shared consumers can mistake refusal text for a summary/answer. Keep
        # the native refusal in the rejected body's private evidence instead.
        detail = "Copilot Responses generation contains a refusal"
        raise CopilotRejectedResponse(
            rjson, detail, terminal_facts=_rejected_terminal_facts(rjson, detail, refusal_parts=tuple(refusal_parts)),
        )
    if tool_calls:
        message["tool_calls"] = tool_calls
    if reasoning_parts:
        message["reasoning_content"] = "\n".join(reasoning_parts)

    # Preserve truncated text/length for consumers owning truncation policy,
    # but never execute incomplete calls even when their JSON happens to parse.
    if exhausted:
        message.pop("tool_calls", None)
    finish_reason = "length" if exhausted else "tool_calls" if tool_calls else "stop"

    created_at = rjson.get("created_at")
    if created_at is not None and not isinstance(created_at, (int, float, str)):
        raise CopilotRejectedResponse(rjson, "Copilot Responses created_at is not a number")
    try:
        created = int(created_at or time.time())
    except (ValueError, TypeError, OverflowError) as error:
        raise CopilotRejectedResponse(rjson, "Copilot Responses created_at is not a number") from error

    return {
        "id": str(rjson.get("id") or "chatcmpl-copilot-responses"),
        "object": "chat.completion",
        "created": created,
        "model": str(rjson.get("model") or requested_model),
        "choices": [{
            "index": 0,
            "message": message,
            "finish_reason": finish_reason,
        }],
        "usage": _copilot_response_usage(rjson),
        **provider_usage_fields(rjson),
    }


def _copilot_chat_completion_to_sse(chat_comp: Dict[str, Any]) -> bytes:
    import json

    choice = (chat_comp.get("choices") or [{}])[0]
    msg = dict(choice.get("message") or {"role": "assistant", "content": ""})
    if "tool_calls" in msg:
        msg["tool_calls"] = [
            {**tc, "index": idx} for idx, tc in enumerate(msg["tool_calls"])
        ]
    chunk = {
        "id": chat_comp.get("id"),
        "object": "chat.completion.chunk",
        "created": chat_comp.get("created"),
        "model": chat_comp.get("model"),
        "choices": [{
            "index": 0,
            "delta": msg,
            "finish_reason": choice.get("finish_reason") or "stop",
        }],
        "usage": chat_comp.get("usage"),
        **provider_usage_fields(chat_comp),
    }
    return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode("utf-8")


def copilot_endpoint(base_url: Any) -> bool:
    """The HTTPS Copilot domain, not a URL substring or a model capability claim."""
    from urllib.parse import urlsplit
    try:
        url = urlsplit(str(base_url or ""))
        host = (url.hostname or "").lower()
        return url.scheme == "https" and (host == "githubcopilot.com" or host.endswith(".githubcopilot.com"))
    except ValueError:
        return False


_PENDING_RESPONSES_ROUTES: contextvars.ContextVar[frozenset[Tuple[str, str]]] = contextvars.ContextVar(
    "ouroboros_pending_responses_routes", default=frozenset(),
)
_FAILED_RESPONSES_ROUTES: contextvars.ContextVar[frozenset[Tuple[str, str]]] = contextvars.ContextVar(
    "ouroboros_failed_responses_routes", default=frozenset(),
)
_RESPONSES_DIRECTIVE_RE = re.compile(
    r"(?:(?:/|\b)v1/responses\b|(?<![a-z0-9_])/responses\b|\bresponses\s+api\b|\buse\s+responses\b)",
    re.IGNORECASE,
)
_CHAT_COMPLETIONS_RE = re.compile(
    r"(?:(?:/|\b)v1/chat/completions\b|(?<![a-z0-9_])/chat/completions\b|\bchat\s+completions\b|\bfunction\s+tools?\b)",
    re.IGNORECASE,
)
_RESPONSES_ACTION_RE = re.compile(
    r"\b(?:use|only\s+supported\s+(?:in|on|with)|requires?|migrate\s+to|switch\s+to)\b",
    re.IGNORECASE,
)


@contextlib.contextmanager
def responses_route_scope() -> Iterator[None]:
    """Isolate per-call reactive /responses surface retries."""
    t1 = _PENDING_RESPONSES_ROUTES.set(frozenset())
    t2 = _FAILED_RESPONSES_ROUTES.set(frozenset())
    try:
        yield
    finally:
        _PENDING_RESPONSES_ROUTES.reset(t1)
        _FAILED_RESPONSES_ROUTES.reset(t2)


def _endpoint_root(base_url: Any) -> str:
    from urllib.parse import urlsplit, urlunsplit
    raw = str(base_url or "").strip()
    if not raw:
        return ""
    try:
        url = urlsplit(raw)
        scheme = url.scheme.lower()
        if scheme not in {"http", "https"} or not url.hostname:
            return ""
        host = url.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        port = url.port
        netloc = f"{host}:{port}" if port is not None and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)) else host
        path = (url.path or "").rstrip("/")
        for suffix in ("/chat/completions", "/responses"):
            if path.endswith(suffix):
                path = path[:-len(suffix)]
                break
        return urlunsplit((scheme, netloc, path, "", ""))
    except ValueError:
        return ""


def azure_openai_responses_endpoint(base_url: Any) -> bool:
    """Azure AI Foundry OpenAI-compatible ``/openai/v1`` endpoint."""
    from ouroboros.decision_models import azure_foundry_origin
    root = _endpoint_root(base_url)
    return bool(root and azure_foundry_origin(root, expected_suffix="/openai/v1"))


def _responses_attachable_endpoint(base_url: Any) -> bool:
    """Eligible OpenAI-compatible HTTP(S) endpoints; excludes direct OpenAI and OpenRouter."""
    from urllib.parse import urlsplit
    root = _endpoint_root(base_url)
    if not root:
        return False
    try:
        host = (urlsplit(root).hostname or "").lower()
    except ValueError:
        return False
    if host in {"api.openai.com", "openrouter.ai"} or host.endswith(".openrouter.ai"):
        return False
    return True


def _route_key(base_url: Any, model: Any) -> Optional[Tuple[str, str]]:
    from ouroboros.request_wire_contract import normalize_endpoint
    ep = normalize_endpoint(_endpoint_root(base_url))
    m = str(model or "").strip().lower()
    if not ep or ep == "provider-default" or not m:
        return None
    return ep, m


def stage_responses_route_retry(base_url: Any, model: Any) -> bool:
    """Stage one per-call reactive retry on ``/responses`` for an eligible compatible route."""
    if not _responses_attachable_endpoint(base_url):
        return False
    key = _route_key(base_url, model)
    if key is None or key in _FAILED_RESPONSES_ROUTES.get() or key in _PENDING_RESPONSES_ROUTES.get():
        return False
    _PENDING_RESPONSES_ROUTES.set(_PENDING_RESPONSES_ROUTES.get() | {key})
    return True


def clear_pending_responses_route(base_url: Any, model: Any, *, mark_failed: bool = False,
                                  evict_learned: bool = False) -> None:
    key = _route_key(base_url, model)
    if key is None:
        return
    _PENDING_RESPONSES_ROUTES.set(_PENDING_RESPONSES_ROUTES.get() - {key})
    if mark_failed:
        _FAILED_RESPONSES_ROUTES.set(_FAILED_RESPONSES_ROUTES.get() | {key})
    if evict_learned:
        from ouroboros.request_wire_contract import evict_responses_route
        evict_responses_route(*key)


def commit_pending_responses_route(base_url: Any, model: Any, *, drive_root: Any = None) -> bool:
    """Persist a reactive ``/responses`` route only after a settled normalized success."""
    key = _route_key(base_url, model)
    if key is None or key not in _PENDING_RESPONSES_ROUTES.get():
        return False
    _PENDING_RESPONSES_ROUTES.set(_PENDING_RESPONSES_ROUTES.get() - {key})
    from ouroboros.request_wire_contract import commit_responses_route
    return commit_responses_route(*key, drive_root=drive_root)


def responses_route_directive(error: Any) -> bool:
    """True only on an explicit 400/422 refusal directing a chat request to ``/responses``."""
    response = getattr(error, "response", None)
    status = getattr(error, "status_code", None) or getattr(response, "status_code", None)
    try:
        status_int = int(status) if status is not None else None
    except (TypeError, ValueError, OverflowError):
        status_int = None
    if status_int not in {400, 422}:
        return False
    body = getattr(error, "body", None)
    node = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else (body if isinstance(body, dict) else {})
    message = str(node.get("message") or str(error or ""))
    return bool(
        _RESPONSES_DIRECTIVE_RE.search(message)
        and _CHAT_COMPLETIONS_RE.search(message)
        and _RESPONSES_ACTION_RE.search(message)
    )


def _is_pending_or_learned_responses_route(base_url: Any, model: Any) -> bool:
    if not _responses_attachable_endpoint(base_url):
        return False
    key = _route_key(base_url, model)
    if key is None or key in _FAILED_RESPONSES_ROUTES.get():
        return False
    if key in _PENDING_RESPONSES_ROUTES.get():
        return True
    from ouroboros.request_wire_contract import read_responses_route
    return read_responses_route(*key)


def _endpoint_may_use_responses(base_url: Any) -> bool:
    """Fast endpoint gate before reading/decoding any request body."""
    if copilot_endpoint(base_url) or azure_openai_responses_endpoint(base_url):
        return True
    if not _responses_attachable_endpoint(base_url):
        return False
    from ouroboros.request_wire_contract import has_learned_responses_endpoint, normalize_endpoint
    ep = normalize_endpoint(_endpoint_root(base_url))
    if not ep or ep == "provider-default":
        return False
    if any(item_ep == ep for item_ep, _ in _PENDING_RESPONSES_ROUTES.get()):
        return True
    return has_learned_responses_endpoint(ep)


def uses_copilot_responses(base_url: Any, model: Any) -> bool:
    """Whether this OpenAI-compatible route translates Chat payloads onto ``/responses``."""
    if copilot_endpoint(base_url) and _copilot_uses_responses_api(model):
        return True
    key = _route_key(base_url, model)
    if key is not None and key in _FAILED_RESPONSES_ROUTES.get():
        return False
    if azure_openai_responses_endpoint(base_url) and str(model or "").strip().lower().startswith(_AZURE_RESPONSES_MODEL_PREFIXES):
        return True
    return _is_pending_or_learned_responses_route(base_url, model)


def _prepare_request(request: Any, httpx_mod: Any):
    if request.method != "POST" or not request.url.path.endswith("/chat/completions"):
        return None
    if not _endpoint_may_use_responses(str(request.url)):
        return None
    try:
        payload = json.loads(request.read())
    except (ValueError, UnicodeError):
        return None
    if not isinstance(payload, dict) or not uses_copilot_responses(str(request.url), payload.get("model")):
        return None
    body = json.dumps(_copilot_chat_to_responses_payload(
        payload, is_copilot=copilot_endpoint(str(request.url)),
    )).encode("utf-8")
    path = request.url.path[:-len("/chat/completions")] + "/responses"
    headers = dict(request.headers)
    headers.update({"content-length": str(len(body)),
                    "accept": "text/event-stream" if payload.get("stream") else "application/json"})
    ext = {**dict(request.extensions), "ouroboros_responses_codec": True}
    return (httpx_mod.Request("POST", request.url.copy_with(path=path), headers=headers,
                              content=body, extensions=ext),
            str(payload.get("model") or ""), bool(payload.get("stream")))


def _convert_response(resp: Any, raw: bytes, model: str, stream: bool, hm: Any, *, observed_output=False):
    # The original body has already been decoded. Keep native metadata but not
    # compression/framing headers for bytes that no longer have that encoding.
    headers = [(k, v) for k, v in resp.headers.multi_items()
               if k.lower() not in {"content-encoding", "content-length", "transfer-encoding", "content-type"}]
    content_type = resp.headers.get("content-type", "application/json")
    if resp.status_code == 200:
        try:
            native = json.loads(raw)
        except (ValueError, UnicodeError) as error:
            raise CopilotRejectedResponse(raw.decode("utf-8", "replace"), "Copilot Responses body is not JSON") from error
        chat = _copilot_responses_to_chat_completion(native, model)
        message = chat["choices"][0]["message"]
        if observed_output and native.get("status") == "completed" and not (message.get("content") or message.get("tool_calls")):
            raise CopilotRejectedResponse(native, "Copilot Responses empty terminal contradicts observed output")
        from ouroboros.copilot_native_custody import observe_native_output
        observe_native_output(native, chat, resp.request)
        raw = _copilot_chat_completion_to_sse(chat) if stream else json.dumps(chat).encode("utf-8")
        content_type = "text/event-stream; charset=utf-8" if stream else "application/json"
    result = hm.Response(resp.status_code, headers=[*headers, ("content-type", content_type)],
                         content=raw, request=resp.request, extensions=resp.extensions, history=resp.history)
    try:
        result.elapsed = resp.elapsed
    except RuntimeError:
        pass  # An injected test response need not have crossed a timed client.
    return result


def attach_copilot_client(client: Any, *, httpx_mod: Any = None, async_client: bool = False):
    """Attach once above httpx mount selection, retaining its native routing.

    This is a public-send wrapper, not a private mount override or a second
    provider send. The native response finishes auth/redirect handling before
    conversion. The last currently registered request hook observes application
    requests after auth/earlier hooks; it does not attest TCP delivery or changes
    a later-installed hook might make. Evidence stays separate from SDK inputs.
    """
    if not _responses_attachable_endpoint(getattr(client, "base_url", None)):
        return client
    http = client._client
    if getattr(http, "_ouroboros_copilot_codec", False):
        return client
    if httpx_mod is None:
        import importlib
        # Inspect the actual client's base, not an optional SDK Default export:
        # compatible SDKs can select httpx2 even when that export is absent.
        backend = next(base.__module__.split(".")[0] for base in type(http).__mro__
                       if base.__module__.split(".")[0] in {"httpx", "httpx2"})
        httpx_mod = importlib.import_module(backend)
    async_client = isinstance(http, httpx_mod.AsyncClient)
    from ouroboros.llm_observability import retain_http_observation

    def observe(request):
        if (request.extensions.get("ouroboros_responses_codec") is True
                or (copilot_endpoint(str(request.url)) and request.url.path.endswith("/responses"))):
            from ouroboros.llm_observability import note_http_projection
            note_http_projection(request)
            retain_http_observation("request_hook", request)

    send = http.send
    if async_client:
        async def hook(request):
            if (request.extensions.get("ouroboros_responses_codec") is True
                    or (copilot_endpoint(str(request.url)) and request.url.path.endswith("/responses"))):
                from ouroboros.llm_observability import note_http_projection
                from ouroboros._usage_wait import postresponse_off_loop
                note_http_projection(request)
                await postresponse_off_loop(retain_http_observation, "request_hook", request,
                                            retain_on_cancel=lambda result, capture: result)

        async def send_async(request, *args, **kwargs):
            prepared = _prepare_request(request, httpx_mod)
            if prepared is None:
                return await send(request, *args, **kwargs)
            native_request, model, stream = prepared
            if stream:
                kwargs["stream"] = True  # Do not let HTTPX buffer native SSE before the codec.
            resp = await send(native_request, *args, **kwargs)
            if stream and resp.status_code == 200 and resp.headers.get("content-type", "").split(";", 1)[0].strip().lower() == "text/event-stream":
                from ouroboros.copilot_responses_stream import read_stream_async
                raw, observed = await read_stream_async(resp)
                return _convert_response(resp, raw, model, stream, httpx_mod, observed_output=observed)
            try:
                raw = await resp.aread()
            except BaseException:
                try:
                    await resp.aclose()
                except BaseException:
                    pass  # A cleanup error cannot mask the primary read/cancel.
                raise
            await resp.aclose()
            from functools import partial
            from ouroboros._usage_wait import postresponse_off_loop
            await postresponse_off_loop(partial(retain_http_observation, "native_response", resp.request,
                                               response=resp, body=raw),
                                        retain_on_cancel=lambda result, capture: result)
            return _convert_response(resp, raw, model, stream, httpx_mod)
        http.send = send_async
        http.event_hooks["request"].append(hook)
    else:
        def send_sync(request, *args, **kwargs):
            prepared = _prepare_request(request, httpx_mod)
            if prepared is None:
                return send(request, *args, **kwargs)
            native_request, model, stream = prepared
            if stream:
                kwargs["stream"] = True
            resp = send(native_request, *args, **kwargs)
            if stream and resp.status_code == 200 and resp.headers.get("content-type", "").split(";", 1)[0].strip().lower() == "text/event-stream":
                from ouroboros.copilot_responses_stream import read_stream
                raw, observed = read_stream(resp)
                return _convert_response(resp, raw, model, stream, httpx_mod, observed_output=observed)
            try:
                raw = resp.read()
            except BaseException:
                try:
                    resp.close()
                except BaseException:
                    pass
                raise
            resp.close()
            retain_http_observation("native_response", resp.request, response=resp, body=raw)
            return _convert_response(resp, raw, model, stream, httpx_mod)
        http.send = send_sync
        http.event_hooks["request"].append(observe)
    http._ouroboros_copilot_codec = True
    return client
