"""One-shot, physically accounted LLM capability probes.

Probe transports deliberately do not use the ordinary chat retry, fallback,
reasoning, cache, or capability-learning paths.  Target resolution and client
construction remain owned by the routing leaf the client composes
(:mod:`ouroboros.llm_routing`); this module only builds the final probe candidate
and dispatches it through the existing physical-attempt accounting seam.
Transport reachability is a separate non-generating metadata observation; it
never reserves a paid attempt or claims the prior generation completed.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from ouroboros.model_concurrency import limit_physical_send

from ouroboros.usage_accounting import (
    UsageScope,
    current_usage_scope,
    physical_attempt_limit,
    usage_scope,
)

PROVIDER_TEST_MAX_TOKENS = 16
PROVIDER_TEST_PROMPT = "Reply OK"


class ProbeEnvelopeError(RuntimeError):
    """A provider returned HTTP success without a completion envelope."""


def _accounted_send(
    target: dict[str, Any],
    candidate: dict[str, Any],
    send,
    *,
    source: str,
) -> Any:
    # Named at the owner leaf, not through the llm.py facade: an llm_* leaf never
    # imports its parent (the composition would cycle), and a test that patches the
    # executor patches llm_attempt, which is where `_execute_candidate` reads it.
    # The import stays lazy so importing this module costs nothing at startup.
    from ouroboros.llm_attempt import (
        _attempt_request,
        _candidate_before_dispatch,
        _execute_candidate,
        _physical_candidate,
        apply_processing_preference,
    )
    from ouroboros.model_slots import resolve_processing_preference

    target = {**target, "processing_preference": resolve_processing_preference(override=target.get("processing_preference"))}
    final_candidate = _physical_candidate(candidate)
    apply_processing_preference(target, final_candidate)
    request = _attempt_request(target, final_candidate, source=source)
    return _execute_candidate(
        request,
        limit_physical_send(target, lambda: send(final_candidate)),
        _candidate_before_dispatch(final_candidate, request),
    )


def accounted_one_shot(target: dict[str, Any], candidate: dict[str, Any], send, *, source: str) -> Any:
    """One accounted provider-test send attributed to ``system:<source>``; at most one physical attempt."""
    task_id = f"system:{source}"
    with usage_scope(UsageScope(task_id=task_id, root_task_id=task_id, category="provider_test",
                                non_task_operation=True, source=source)), physical_attempt_limit(1):
        return _accounted_send(target, candidate, send, source=source)


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, (dict, list, str, int, float, bool)):
        return value
    for method_name in ("model_dump", "dict"):
        method = getattr(value, method_name, None)
        if callable(method):
            try:
                return method()
            except Exception:
                pass
    json_method = getattr(value, "json", None)
    if callable(json_method):
        try:
            parsed = json_method()
            return parsed if not isinstance(parsed, str) else value
        except Exception:
            pass
    try:
        return vars(value)
    except TypeError:
        return value


def _valid_completion_envelope(response: Any, provider: str) -> bool:
    payload = _plain(response)
    if not isinstance(payload, dict):
        return False
    if provider == "anthropic":
        return isinstance(payload.get("content"), list)
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return False
    first = _plain(choices[0])
    if not isinstance(first, dict) or "message" not in first:
        return False
    return isinstance(_plain(first.get("message")), dict)


def _error_text(exc: BaseException) -> str:
    """Combine safely-read HTTP response body text and exception string for error classification."""
    parts: list[str] = []
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            body = response.text
        except Exception:
            body = ""
        if isinstance(body, str) and body.strip():
            parts.append(body.strip())
    exc_str = str(exc or "").strip()
    if exc_str and (not parts or exc_str not in parts[0]):
        if parts and parts[0] in exc_str:
            return exc_str
        parts.append(exc_str)
    return " | ".join(parts) if parts else type(exc).__name__


def _error_facts(exc: BaseException) -> tuple[Optional[int], str, str]:
    capture = getattr(exc, "physical_attempt_capture", None)
    response = getattr(exc, "response", None)
    status = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
    if status is None and capture is not None:
        status = getattr(capture, "provider_status_code", None)
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError, OverflowError):
        status = None
    code = str(getattr(exc, "code", "") or "").strip().lower()
    error_type = str(getattr(exc, "type", "") or "").strip().lower()
    if capture is not None:
        code = str(getattr(capture, "provider_code", "") or code).strip().lower()
        error_type = str(
            getattr(capture, "provider_error_type", "") or error_type
        ).strip().lower()
    return status, code, error_type


def controlled_probe_error(exc: BaseException) -> dict[str, Any]:
    """Map typed transport facts to one bounded, provider-neutral reason."""
    status, code, error_type = _error_facts(exc)
    credit_codes = {
        # Z.ai answers plan exhaustion as HTTP 429 code 1113 "Insufficient
        # balance" (billing, not rate limiting; a Coding Plan key on the
        # pay-as-you-go endpoint lands here too).
        "1113",
        "billing_hard_limit_reached",
        "credit_balance_too_low",
        "credits_exhausted",
        "insufficient_credits",
        "insufficient_quota",
    }
    model_codes = {"model_not_found", "unknown_model"}

    if status == 402 or code in credit_codes or error_type in credit_codes:
        reason = "No credits"
    elif status == 401:
        reason = "Invalid key"
    elif status == 403:
        reason = "Access denied"
    elif status == 404 or code in model_codes or error_type in model_codes:
        reason = "Model unavailable"
    elif status == 429:
        reason = "Rate limited"
    elif status is not None and 500 <= status < 600:
        reason = "Provider unavailable"
    else:
        timeout_types: tuple[type[BaseException], ...] = (TimeoutError,)
        connect_types: tuple[type[BaseException], ...] = (ConnectionError,)
        try:
            import httpx

            timeout_types += (httpx.TimeoutException,)
            connect_types += (httpx.ConnectError, httpx.TransportError)
        except Exception:  # pragma: no cover - dependency is shipped
            pass
        try:
            import requests

            timeout_types += (requests.Timeout,)
            connect_types += (requests.ConnectionError,)
        except Exception:  # pragma: no cover - dependency is shipped
            pass
        try:
            import openai

            timeout_types += (openai.APITimeoutError,)
            connect_types += (openai.APIConnectionError,)
        except Exception:  # pragma: no cover - dependency is shipped
            pass
        from ouroboros.net_transport import ExtraCaBundleError

        if isinstance(exc, ExtraCaBundleError):
            reason = str(exc)  # the owner's trust bundle, not the provider, is what failed
        elif getattr(exc, "stream_rejected", False):
            reason = "Provider response rejected"
        elif getattr(exc, "stream_incomplete", False):
            reason = "Provider outcome unknown"
        elif isinstance(exc, timeout_types):
            reason = "Timed out"
        elif isinstance(exc, connect_types):
            reason = "Could not reach provider"
        else:
            reason = "Model request failed"
    return {
        "ok": False,
        "error": reason,
        "status_code": status,
        "exception_type": type(exc).__name__,
    }


def _probe_candidate(target: Mapping[str, Any]) -> dict[str, Any]:
    provider = str(target.get("provider") or "")
    model = str(target.get("resolved_model") or "")
    # The send path's provider-wide rule (``_build_remote_kwargs``): official direct
    # OpenAI Chat takes the current completion-token carrier for every model; a model
    # name is not evidence of which carrier a route accepts.
    token_key = "max_completion_tokens" if provider == "openai" else "max_tokens"
    candidate: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": PROVIDER_TEST_PROMPT}],
        token_key: PROVIDER_TEST_MAX_TOKENS,
    }
    if provider == "openrouter":
        candidate["extra_body"] = {"provider": {"allow_fallbacks": False}}
    return candidate


def _target_is_configured(target: Mapping[str, Any]) -> bool:
    provider = str(target.get("provider") or "")
    if provider == "openai-compatible":
        return bool(str(target.get("base_url") or "").strip())
    if provider == "gigachat":
        return bool(
            str(target.get("api_key") or "").strip()
            or (
                str(target.get("user") or "").strip()
                and str(target.get("password") or "").strip()
            )
        )
    return bool(str(target.get("api_key") or "").strip())


def probe_provider_readiness(
    client,
    model: str,
    *,
    settings: Mapping[str, Any],
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Send one short request through one request-local provider target."""
    target: dict[str, Any] = {}
    remote_client = None
    try:
        target = client._resolve_remote_target(model, settings=settings)
        from ouroboros.model_slots import resolve_processing_preference
        target["processing_preference"] = resolve_processing_preference(settings=dict(settings))
        if not _target_is_configured(target):
            return {
                "ok": False,
                "error": "Provider is not configured",
                "status_code": None,
                "exception_type": "ProviderNotConfigured",
            }
        candidate = _probe_candidate(target)
        provider = str(target.get("provider") or "")

        if provider in {
            "openrouter", "openai", "openai-compatible", "minimax", "cloudru",
            "deepseek", "zai",
        }:
            remote_client = client._new_remote_client(target)

            def send_openai(payload):
                from ouroboros.copilot_responses import copilot_response_failure

                scoped = remote_client.with_options(timeout=timeout)
                try:
                    return scoped.chat.completions.create(**payload)
                except Exception as error:
                    failure = copilot_response_failure(error)
                    if failure is None:
                        raise
                # Restore the typed fact inside accounting, not just in the
                # display mapper after an SDK connection wrapper was settled.
                raise failure

            dispatch = send_openai

        elif provider == "anthropic":
            import requests

            url = f"{str(target.get('base_url') or '').rstrip('/')}/messages"
            headers = {
                "x-api-key": str(target.get("api_key") or ""),
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            }

            def send_anthropic(payload):
                from ouroboros.llm_attempt import processing_contract_headers
                from ouroboros.net_transport import requests_verify_kwargs
                response = requests.post(
                    url, headers={**headers, **processing_contract_headers(target, payload)}, json=payload, timeout=float(timeout),
                    **requests_verify_kwargs(),
                )
                response.raise_for_status()
                return response

            dispatch = send_anthropic

        elif provider == "gigachat":
            # The GigaChat library otherwise imports GIGACHAT_ACCESS_TOKEN from
            # the environment.  A stale inherited token makes its auth wrapper
            # resend once after 401 even when transport retries are disabled.
            remote_client = client._new_gigachat_client(
                {**target, "access_token": ""}, timeout=timeout, max_retries=0,
            )

            def send_gigachat(payload):
                return remote_client.chat(payload)

            dispatch = send_gigachat

        else:
            raise ValueError("unsupported provider route")

        try:
            response = accounted_one_shot(target, candidate, dispatch, source="provider_test")
        except Exception as exc:
            status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
            low = _error_text(exc).lower()
            retried = False
            if (
                provider in {
                    "openrouter", "openai", "openai-compatible", "minimax", "cloudru",
                    "deepseek", "zai",
                }
                and status in {400, 422}
                and any(marker in low for marker in ("unsupported", "not supported"))
            ):
                for src, dst in (
                    ("max_tokens", "max_completion_tokens"),
                    ("max_completion_tokens", "max_tokens"),
                ):
                    if src in candidate and dst not in candidate and src in low and dst in low:
                        swapped = dict(candidate)
                        swapped[dst] = swapped.pop(src)
                        response = accounted_one_shot(target, swapped, dispatch, source="provider_test")
                        retried = True
                        break
            if not retried:
                raise
        if not _valid_completion_envelope(response, provider):
            raise ProbeEnvelopeError("provider returned no completion envelope")
        return {
            "ok": True,
            "status_code": 200,
            "exception_type": "",
        }
    except Exception as exc:
        return controlled_probe_error(exc)
    finally:
        close = getattr(remote_client, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


THINKING_PROBE_PROMPT = "What is 2+2? Reply with just the number."
THINKING_PROBE_MAX_TOKENS = 128
_ANTHROPIC_THINKING_LEVELS: tuple[str, ...] = ("none", "low", "medium", "high", "xhigh", "max")
_OPENAI_THINKING_LEVELS: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_EFFORT_PARAM_MARKERS: tuple[str, ...] = ("effort", "reasoning", "thinking", "output_config")
_EFFORT_VALUE_MARKERS: tuple[str, ...] = (
    "unsupported value", "unsupported_value", "invalid value", "invalid_value",
    "enum", "not supported", "unsupported", "unrecognized", "unknown parameter",
    "must be one of", "supported values", "allowed values", "invalid", "not allowed",
)
_NON_EFFORT_PARAM_MARKERS: tuple[str, ...] = (
    "max_tokens", "max_completion_tokens", "max_output_tokens",
    "messages", "api-version", "api_version", "deployment",
)
_RESPONSES_FALLBACK_STATUSES = frozenset({404, 405, 501})


def _is_effort_rejection_text(text: str) -> bool:
    low = str(text or "").lower()
    has_non_effort = any(marker in low for marker in _NON_EFFORT_PARAM_MARKERS)
    if has_non_effort and ("budget" in low or "exceeds" in low or "greater than" in low or "less than" in low):
        return False
    has_rejection = any(marker in low for marker in _EFFORT_VALUE_MARKERS)
    if not has_rejection:
        return False
    if any(marker in low for marker in _EFFORT_PARAM_MARKERS):
        return not has_non_effort
    return not has_non_effort


def _classify_thinking_probe_error(exc: BaseException) -> tuple[str, Optional[int], str]:
    """Distinguish effort-specific rejection (400/422) from inconclusive/request-shape or transient errors."""
    status, code, error_type = _error_facts(exc)
    full_text = _error_text(exc)
    detail = full_text[:300]
    if status in {400, 422}:
        if _is_effort_rejection_text(full_text):
            return "unsupported", status, detail
        return "error", status, detail
    if status in {401, 403, 404, 405, 501}:
        return "error", status, detail
    if status == 429 or (status is not None and 500 <= status < 600):
        return "transient_error", status, detail
    if code in {"model_not_found", "unknown_model"} or error_type in {"model_not_found", "unknown_model"}:
        return "error", status, detail
    if type(exc).__name__ == "BudgetExceeded":
        return "error", status, detail
    return "transient_error", status, detail


def _anthropic_thinking_accepted(payload: Any, level: str) -> tuple[Optional[bool], str]:
    data = _plain(payload)
    if not isinstance(data, dict):
        return None, "invalid anthropic response envelope"
    content = data.get("content")
    stop_reason = str(data.get("stop_reason") or "").strip().lower()
    if not isinstance(content, list) or not (content or stop_reason in {"end_turn", "max_tokens", "stop_sequence"}):
        return None, "invalid anthropic response envelope"
    if level == "none":
        for block in content:
            if isinstance(block, dict) and str(block.get("type") or "").strip().lower() in {
                "thinking", "redacted_thinking",
            }:
                return False, "returned thinking block when thinking disabled"
    return True, "accepted"


def _openai_responses_thinking_accepted(payload: Any, level: str) -> tuple[Optional[bool], str]:
    data = _plain(payload)
    if not isinstance(data, dict) or data.get("error"):
        return None, "invalid responses envelope"
    status = str(data.get("status") or "").strip().lower()
    output = data.get("output")
    incomplete_details = data.get("incomplete_details")
    has_output = isinstance(output, list) and len(output) > 0
    truncated_ok = isinstance(incomplete_details, dict) and incomplete_details.get("reason") == "max_output_tokens"
    if status == "completed":
        if not has_output:
            return None, "invalid responses envelope"
    elif status == "incomplete":
        if not truncated_ok:
            return None, f"incomplete responses status ({(incomplete_details or {}).get('reason') or 'unknown'})"
    else:
        return None, "invalid responses envelope"
    if level == "none":
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        details = usage.get("output_tokens_details") if isinstance(usage.get("output_tokens_details"), dict) else {}
        rtok = details.get("reasoning_tokens")
        if isinstance(rtok, (int, float)) and not isinstance(rtok, bool) and rtok > 0:
            return False, f"produced {int(rtok)} reasoning_tokens for effort=none"
        output_items = output if isinstance(output, list) else []
        for item in output_items:
            if isinstance(item, dict) and str(item.get("type") or "").strip().lower() == "reasoning":
                return False, "returned reasoning output item for effort=none"
    return True, "accepted"


def _openai_chat_thinking_accepted(payload: Any, level: str) -> tuple[Optional[bool], str]:
    data = _plain(payload)
    if not _valid_completion_envelope(data, "openai-compatible"):
        return None, "invalid chat completion envelope"
    first = _plain(data["choices"][0])
    msg = _plain(first.get("message")) if isinstance(first, dict) else {}
    finish = str(first.get("finish_reason") or "").strip().lower() if isinstance(first, dict) else ""
    has_signal = isinstance(msg, dict) and (
        bool(str(msg.get("content") or "").strip())
        or bool(str(msg.get("reasoning_content") or msg.get("reasoning") or "").strip())
        or bool(msg.get("tool_calls"))
    )
    if not has_signal and finish not in {"stop", "length"}:
        return None, "invalid chat completion envelope"
    if level == "none":
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
        rtok = details.get("reasoning_tokens")
        if isinstance(rtok, (int, float)) and not isinstance(rtok, bool) and rtok > 0:
            return False, f"produced {int(rtok)} reasoning_tokens for reasoning_effort=none"
        if isinstance(msg, dict) and str(msg.get("reasoning_content") or msg.get("reasoning") or "").strip():
            return False, "returned reasoning_content for reasoning_effort=none"
    return True, "accepted"


def _use_responses_wire(base_url: str, resolved_model: str, inference_tasks: Any) -> bool:
    tasks = {str(t).strip().lower() for t in (inference_tasks or ()) if str(t).strip()}
    if "responses" in tasks:
        return True
    from ouroboros.copilot_responses import uses_copilot_responses
    return bool(uses_copilot_responses(base_url, resolved_model))


def probe_thinking_capabilities(
    target: Mapping[str, Any],
    *,
    settings: Mapping[str, Any],
    inference_tasks: tuple[str, ...] | list[str] = (),
    timeout: float = 20.0,
    inherit_usage_scope: bool = False,
) -> dict[str, Any]:
    """Empirical, physically accounted thinking-level probe with zero external dependencies.

    ``target`` is already resolved by the caller via :func:`ouroboros.llm_routing.resolve_target`
    (keeping ``llm_probe`` strictly acyclic with ``llm_routing``).
    Sends tiny isolated arithmetic requests (128-token output cap, zero history/tools)
    in parallel through ``accounted_one_shot(..., source='thinking_probe')`` or, when
    ``inherit_usage_scope=True`` with an active scope, under the initiating task's
    ``UsageScope`` so root/group budget caps bind.
    Transient failures (429/5xx/timeout/connect) yield ``status='transient_error'``
    and never mark an effort level unsupported.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import httpx
    from ouroboros.llm_attempt import processing_contract_headers
    from ouroboros.model_slots import resolve_processing_preference
    from ouroboros.net_transport import copilot_compatible_headers, verify_kwargs
    from ouroboros.settings_scales import EFFORT_SCALE
    from ouroboros.utils import utc_now_iso

    probed_at = utc_now_iso()
    if not isinstance(target, Mapping):
        return {
            "status": "error", "wire": "", "reasoning_efforts": [],
            "reasoning_off_supported": False, "results": {},
            "probed_at": probed_at, "error": "Resolved target mapping is required",
        }
    target = dict(target)

    target["processing_preference"] = resolve_processing_preference(settings=dict(settings))
    if not _target_is_configured(target):
        return {
            "status": "error", "wire": "", "reasoning_efforts": [],
            "reasoning_off_supported": False, "results": {},
            "probed_at": probed_at, "error": "Provider is not configured",
        }

    provider = str(target.get("provider") or "").strip().lower()
    base_url = str(target.get("base_url") or "").strip().rstrip("/")
    api_key = str(target.get("api_key") or "").strip()
    resolved_model = str(target.get("resolved_model") or "").strip()
    extra_headers = dict(target.get("default_headers") or {})

    if provider == "anthropic":
        wire = "anthropic_messages"
        url = f"{base_url}/messages"
        levels = _ANTHROPIC_THINKING_LEVELS
        base_headers = {
            **extra_headers,
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
    elif provider in {"openai-compatible", "openai", "openrouter", "minimax", "cloudru", "deepseek", "zai"}:
        use_responses = _use_responses_wire(base_url, resolved_model, inference_tasks)
        wire = "openai_responses" if use_responses else "openai_chat_completions"
        url = f"{base_url}/responses" if use_responses else f"{base_url}/chat/completions"
        levels = _OPENAI_THINKING_LEVELS
        base_headers = {
            **copilot_compatible_headers(base_url, api_key),
            **extra_headers,
            "content-type": "application/json",
            **({"Authorization": f"Bearer {api_key}"} if api_key else {}),
        }
    else:
        return {
            "status": "error", "wire": "", "reasoning_efforts": [],
            "reasoning_off_supported": False, "results": {},
            "probed_at": probed_at, "error": f"Unsupported provider for thinking probe: {provider}",
        }

    parent_scope = current_usage_scope() if inherit_usage_scope else None

    def _dispatch_accounted(local_target: dict[str, Any], payload: dict[str, Any], send) -> Any:
        if inherit_usage_scope and parent_scope is not None:
            with usage_scope(parent_scope), physical_attempt_limit(1):
                return _accounted_send(local_target, payload, send, source="thinking_probe")
        return accounted_one_shot(local_target, payload, send, source="thinking_probe")

    def _probe_wire(active_wire: str, active_url: str) -> dict[str, dict[str, Any]]:
        def _run_one(level: str) -> tuple[str, dict[str, Any]]:
            local_target = dict(target)
            if active_wire == "anthropic_messages":
                if level == "none":
                    candidate: dict[str, Any] = {
                        "model": resolved_model,
                        "messages": [{"role": "user", "content": THINKING_PROBE_PROMPT}],
                        "max_tokens": THINKING_PROBE_MAX_TOKENS,
                        "thinking": {"type": "disabled"},
                    }
                else:
                    candidate = {
                        "model": resolved_model,
                        "messages": [{"role": "user", "content": THINKING_PROBE_PROMPT}],
                        "max_tokens": THINKING_PROBE_MAX_TOKENS,
                        "thinking": {"type": "adaptive"},
                        "output_config": {"effort": level},
                    }
            elif active_wire == "openai_responses":
                candidate = {
                    "model": resolved_model,
                    "input": THINKING_PROBE_PROMPT,
                    "max_output_tokens": THINKING_PROBE_MAX_TOKENS,
                    "reasoning": {"effort": level},
                }
            else:
                candidate = {
                    "model": resolved_model,
                    "messages": [{"role": "user", "content": THINKING_PROBE_PROMPT}],
                    "max_completion_tokens": THINKING_PROBE_MAX_TOKENS,
                    "reasoning_effort": level,
                }

            def dispatch(payload: dict[str, Any]) -> Any:
                headers = {**base_headers, **processing_contract_headers(local_target, payload)}
                resp = httpx.post(active_url, headers=headers, json=payload, timeout=float(timeout), **verify_kwargs())
                resp.raise_for_status()
                return resp

            try:
                try:
                    response = _dispatch_accounted(local_target, candidate, dispatch)
                except Exception as exc:
                    err_status, _code, _etype = _error_facts(exc)
                    low = _error_text(exc).lower()
                    if (
                        active_wire == "openai_chat_completions"
                        and err_status in {400, 422}
                        and "max_completion_tokens" in candidate
                        and "max_completion_tokens" in low
                        and ("max_tokens" in low or "unsupported" in low or "not supported" in low)
                    ):
                        swapped = dict(candidate)
                        swapped["max_tokens"] = swapped.pop("max_completion_tokens")
                        response = _dispatch_accounted(local_target, swapped, dispatch)
                    else:
                        raise
            except Exception as exc:
                outcome, err_status, detail = _classify_thinking_probe_error(exc)
                return level, {
                    "supported": False if outcome == "unsupported" else None,
                    "status": outcome,
                    "http_status": err_status,
                    "detail": detail,
                }

            if active_wire == "anthropic_messages":
                accepted, detail = _anthropic_thinking_accepted(response, level)
            elif active_wire == "openai_responses":
                accepted, detail = _openai_responses_thinking_accepted(response, level)
            else:
                accepted, detail = _openai_chat_thinking_accepted(response, level)

            if accepted is None:
                return level, {
                    "supported": None,
                    "status": "error",
                    "http_status": 200,
                    "detail": detail,
                }
            return level, {
                "supported": accepted,
                "status": "supported" if accepted else "unsupported",
                "http_status": 200,
                "detail": detail,
            }

        results: dict[str, dict[str, Any]] = {}
        import contextvars
        with ThreadPoolExecutor(max_workers=len(levels)) as pool:
            if inherit_usage_scope:
                futures = [pool.submit(contextvars.copy_context().run, _run_one, lvl) for lvl in levels]
            else:
                futures = [pool.submit(_run_one, lvl) for lvl in levels]
            for fut in as_completed(futures):
                lvl, res = fut.result()
                results[lvl] = res
        return {lvl: results[lvl] for lvl in levels if lvl in results}

    ordered_results = _probe_wire(wire, url)
    if (
        wire == "openai_responses"
        and not any(res.get("status") in {"supported", "unsupported"} for res in ordered_results.values())
        and any(res.get("http_status") in _RESPONSES_FALLBACK_STATUSES for res in ordered_results.values())
    ):
        wire = "openai_chat_completions"
        url = f"{base_url}/chat/completions"
        ordered_results = _probe_wire(wire, url)

    statuses = {res["status"] for res in ordered_results.values()}
    supported_set = {lvl for lvl, res in ordered_results.items() if res.get("supported") is True}
    ordered_efforts = [tier for tier in EFFORT_SCALE if tier in supported_set]

    if "transient_error" in statuses:
        overall = "transient_error"
        error_msg = next(
            (res["detail"] for res in ordered_results.values() if res["status"] == "transient_error"),
            "transient probe error",
        )
    elif "error" in statuses and not supported_set:
        overall = "error"
        error_msg = next(
            (res["detail"] for res in ordered_results.values() if res["status"] == "error"),
            "probe error",
        )
    elif "error" in statuses:
        overall = "transient_error"
        error_msg = next(
            (res["detail"] for res in ordered_results.values() if res["status"] == "error"),
            "partial probe error",
        )
    else:
        overall = "ok"
        error_msg = ""

    return {
        "status": overall,
        "wire": wire,
        "reasoning_efforts": ordered_efforts,
        "reasoning_off_supported": "none" in ordered_efforts,
        "results": ordered_results,
        "probed_at": probed_at,
        "error": error_msg,
    }


__all__ = [
    "PROVIDER_TEST_MAX_TOKENS",
    "PROVIDER_TEST_PROMPT",
    "THINKING_PROBE_MAX_TOKENS",
    "THINKING_PROBE_PROMPT",
    "accounted_one_shot",
    "controlled_probe_error",
    "probe_provider_readiness",
    "probe_thinking_capabilities",
]


def upstream_transport_reachable(llm: Any, model: str, *, timeout: float,
                                 model_role: str = "main", account_override: Optional[str] = None,
                                 observed_after: Optional[float] = None, expected_route: Optional[dict] = None) -> dict:
    """Non-generating observation of the selected upstream, never a paid probe."""
    import logging
    import time
    from ouroboros.deadline_utils import parse_deadline_ts
    from ouroboros.utils import utc_now_iso
    from ouroboros.provider_models import parse_claudexor_model, provider_for_model
    from ouroboros.transport_custody import is_loopback_base_url
    try:
        if provider_for_model(model) == "claudexor":
            from ouroboros.llm_claudexor import catalog_admits_model, model_catalog
            from ouroboros.model_slots import MODEL_ACCOUNTS_KEY, model_role_option
            source, native_model = parse_claudexor_model(model)
            account = (model_role_option(MODEL_ACCOUNTS_KEY, model_role)
                       if account_override is None else account_override)
            effective = expected_route or {}
            effective_profile = effective.get("credentialProfileId")
            if (effective.get("source", source) != source
                    or effective.get("model") not in (None, native_model)
                    or (account and effective_profile and account != effective_profile)):
                return {}
            account = account or effective_profile
            started = time.time() if observed_after is None else observed_after
            catalog = model_catalog(source, account or None, requested_model=native_model,
                                    timeout_sec=timeout)
            observed = parse_deadline_ts(catalog.get("observedAt"))
            # The existing model catalog owner performs fresh upstream discovery.
            # Old/cache-only metadata cannot establish recovery from this outage.
            if (catalog.get("source") == source and catalog.get("provenance") == "provider_http"
                    and observed and observed.timestamp() >= started
                    and (not account or catalog.get("credentialProfileId") == account)
                    and (not effective.get("accountFingerprint")
                         or catalog.get("accountFingerprint") == effective["accountFingerprint"])
                    and catalog_admits_model(catalog, native_model)):
                return {"kind": "upstream_catalog", "source": source,
                        "observed_at": catalog["observedAt"], "provenance": catalog["provenance"],
                        "credential_profile_id": catalog.get("credentialProfileId"),
                        "account_fingerprint": catalog.get("accountFingerprint")}
            return {}
        target = llm._resolve_remote_target(model)
        url = str(target.get("base_url") or "")
        if not url or is_loopback_base_url(url):
            return {}
        import httpx
        # Metadata carries no cognitive in-flight lease. Reuse the ordinary
        # connection allowance for every HEAD phase, not the LLM read window.
        timeout = min(float(timeout), float(llm._no_proxy_timeout(timeout).connect))
        from ouroboros.net_transport import verify_kwargs
        with httpx.Client(trust_env=False, timeout=timeout, follow_redirects=False, **verify_kwargs()) as client:
            response = client.head(url)
        # An upstream HTTP refusal still proves connectivity. A gateway/server
        # outage does not. This says nothing about the old generation's outcome.
        if 200 <= response.status_code < 500:
            return {"kind": "upstream_http", "status_code": response.status_code,
                    "observed_at": utc_now_iso()}
    except Exception:
        logging.getLogger(__name__).debug("upstream transport still unavailable", exc_info=True)
    return {}
