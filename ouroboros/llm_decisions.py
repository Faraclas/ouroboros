"""``decide()``: one typed, physically accounted Decisions API call.

A decision model answers bounded questions (choice, predicate, score) about one input with
probabilities and no prose. This module owns the provider-neutral question/result shapes, the two
wire dialects (``decision_models``) and the single send. One call is exactly one physical attempt
through the existing accounting seam (``llm_probe._accounted_send``: reservation, durable
candidate, concurrency slot, Stop/deadline window, settlement from reported usage). There is no
retry, fallback, reasoning or chat request-wire recovery: a decision request carries no optional
chat parameter to recover, and a caller such as a Safety pre-screen escalates instead of retrying.

Every outcome is a returned ``DecisionResult``; a failure carries a stable ``error_class`` and
never raises, so a caller can treat any non-success as "no decision" without blocking.
Cost stays with the attempt ledger (``attempt_id``): reported tokens are known, a price this
install cannot derive stays unknown there, never zero here.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any, Iterable, Mapping, Optional

from ouroboros.decision_models import (
    AZURE_DEPLOYMENTS_API_VERSION, DECISION_PROTOCOLS, OPENAI_DECISIONS, SYSTEMONE,
    azure_foundry_origin, decision_endpoint, foundry_decision_protocol, listed_decision_protocol,
)

DEFAULT_DECISION_TIMEOUT_SEC = 30.0
_PROTOCOL_CACHE_TTL_SEC = 3600.0
# (credential scope, base URL, model) -> (monotonic time, protocol). The scope is a digest of the
# key sent, never the key itself, so two accounts on one base URL never share metadata.
_PROTOCOL_CACHE: dict[tuple[str, str, str], tuple[float, str]] = {}
_QUESTION_TYPES = ("choice", "predicate", "score")
_PROBE_REASON_CLASSES = {
    "No credits": "no_credits", "Invalid key": "auth", "Access denied": "access_denied",
    "Model unavailable": "model_unavailable", "Rate limited": "rate_limited",
    "Provider unavailable": "provider_unavailable", "Timed out": "timeout",
    "Could not reach provider": "connect", "Provider response rejected": "malformed_response",
    "Provider outcome unknown": "outcome_unknown",
}


@dataclass(frozen=True)
class DecisionAnswer:
    """One question's answer. ``kind`` is choice, predicate, score or refusal."""

    name: str
    kind: str
    choice: Optional[str] = None
    probability: Optional[float] = None  # predicate: P(true)
    score: Optional[float] = None  # score: probability-weighted level index
    confidence: Optional[float] = None
    probabilities: dict[str, float] = field(default_factory=dict)  # choice value / score label -> p

    @property
    def refused(self) -> bool:
        return self.kind == "refusal"


@dataclass(frozen=True)
class DecisionResult:
    """``label``/``confidence``/``abstained`` describe the first question: its choice, the most
    probable score level, or ``"true"``/``"false"`` for a predicate (confidence max(p, 1-p) unless the
    provider states one). ``refused`` is true when any question was refused. ``error_class`` is ''
    on success, else one of: invalid_question, not_configured, unsupported_model, unsupported_input, auth,
    access_denied, no_credits, model_unavailable, invalid_request, redirect_refused, rate_limited,
    provider_unavailable, timeout, connect, malformed_response, outcome_unknown, not_dispatched,
    request_failed."""

    ok: bool
    model: str
    protocol: str = ""
    label: str = ""
    confidence: Optional[float] = None
    abstained: bool = False
    refused: bool = False
    answers: dict[str, DecisionAnswer] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    request_id: str = ""
    attempt_id: str = ""
    error_class: str = ""
    status_code: Optional[int] = None
    latency_ms: int = 0


@dataclass(frozen=True)
class _Question:
    name: str
    kind: str
    instructions: str
    options: tuple[tuple[str, str], ...] = ()  # choice values or score levels (label, description)
    criteria: tuple[str, str] = ("", "")  # predicate: (true means, false means)


def _question(spec: Mapping[str, Any]) -> _Question:
    if not isinstance(spec, Mapping):
        raise ValueError("each question is a mapping")
    name, kind = str(spec.get("name") or "").strip(), str(spec.get("type") or "").strip()
    instructions = str(spec.get("instructions") or "").strip()
    if not name or kind not in _QUESTION_TYPES or not instructions:
        raise ValueError("each question needs a name, a type (choice, predicate or score) and instructions")
    raw = spec.get("choices") if kind == "choice" else spec.get("levels") if kind == "score" else None
    options: list[tuple[str, str]] = []
    for item in (raw.items() if isinstance(raw, Mapping) else raw or ()):
        if isinstance(item, Mapping):
            item = (item.get("value") or item.get("label"), item.get("description"))
        label, description = (item, "") if isinstance(item, str) else (item[0], item[1] if len(item) > 1 else "")
        options.append((str(label or "").strip(), str(description or "").strip()))
    if kind != "predicate" and (len(options) < 2 or any(not label for label, _ in options)
                                or len({label for label, _ in options}) != len(options)):
        raise ValueError(f"question {name!r} needs at least two distinct labelled options")
    criteria = spec.get("criteria") if kind == "predicate" else None
    pair = (str(criteria.get("true") or "").strip(), str(criteria.get("false") or "").strip()) if isinstance(criteria, Mapping) else ("", "")
    return _Question(name, kind, instructions, tuple(options), pair)


def _text(state: Any) -> str:
    return state if isinstance(state, str) else json.dumps(state, ensure_ascii=False)


def _openai_payload(model: str, state: Any, questions: list[_Question], images: list[dict]) -> dict:
    wire = []
    for q in questions:
        item: dict[str, Any] = {"type": q.kind, "name": q.name, "instructions": q.instructions}
        if q.kind == "predicate" and any(q.criteria):
            item["instructions"] += f"\nTrue means: {q.criteria[0]}\nFalse means: {q.criteria[1]}"
        elif q.kind == "choice":
            item["choices"] = [{"value": v, **({"description": d} if d else {})} for v, d in q.options]
        elif q.kind == "score":
            item["levels"] = [{"label": v, **({"description": d} if d else {})} for v, d in q.options]
        wire.append(item)
    text = _text(state)
    content: Any = text if not images else [{"role": "user", "content": [
        {"type": "input_text", "text": text},
        *({"type": "input_image", "image_url": f"data:{image['media_type']};base64,{image['data_base64']}"}
          for image in images)]}]
    return {"model": model, "input": content, "questions": wire}


def _systemone_payload(model: str, state: Any, questions: list[_Question], images: list[dict]) -> dict:
    wire: dict[str, Any] = {}
    for q in questions:
        item: dict[str, Any] = {"type": "noul" if q.kind == "predicate" else q.kind, "instructions": q.instructions}
        if q.kind == "predicate" and any(q.criteria):
            item["criteria"] = {"true": q.criteria[0], "false": q.criteria[1]}
        elif q.kind == "choice":
            item["criteria"] = {v: d or v for v, d in q.options}
        elif q.kind == "score":
            item["criteria"] = [f"{v}: {d}" if d else v for v, d in q.options]
        wire[q.name] = item
    payload: dict[str, Any] = {"model": model, "state": state, "questions": wire}
    if images:
        names = [f"image_{index}.{image['media_type'].split('/', 1)[1]}" for index, image in enumerate(images)]
        payload["assets"] = {name: {"type": "image", "format": name.rsplit(".", 1)[1],
                                    "data_base64": image["data_base64"]} for name, image in zip(names, images)}
        # The live-verified text form (2026-12-13); a JSON state is serialized so none of its
        # fields can collide with the asset references.
        payload["state"] = f"{_text(state)}\n{' '.join(f'image:{name}' for name in names)}"
    return payload


def _number(value: Any) -> Optional[float]:
    """A present JSON number as a finite float; absent or non-numeric is None. NaN, infinity or a
    number too large for a float raise ValueError, so the decode boundary reports malformed_response
    instead of silently dropping the value."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError("number out of float range") from exc
    if not math.isfinite(number):
        raise ValueError("non-finite number")
    return number


def _unit(value: Optional[float]) -> bool:
    """Absent, or a probability-like value in [0, 1] (NaN and infinities fail the comparison)."""
    return value is None or 0.0 <= value <= 1.0


def _openai_answers(body: dict, questions: list[_Question]) -> dict[str, DecisionAnswer]:
    answers = {}
    levels = {q.name: {str(i): label for i, (label, _) in enumerate(q.options)} for q in questions if q.kind == "score"}
    for raw in body.get("answers") or []:
        if not isinstance(raw, dict):
            continue
        rows = raw.get("probabilities") if isinstance(raw.get("probabilities"), list) else []
        index = levels.get(str(raw.get("name") or ""), {})
        probabilities = {str(row.get("label") or index.get(str(row.get("value")), row.get("value"))): float(row["probability"])
                         for row in rows if isinstance(row, dict) and _number(row.get("probability")) is not None}
        answers[str(raw.get("name") or "")] = DecisionAnswer(
            name=str(raw.get("name") or ""), kind=str(raw.get("type") or ""),
            choice=None if raw.get("choice") is None else str(raw["choice"]),
            probability=_number(raw.get("probability")), score=_number(raw.get("score")),
            confidence=_number(raw.get("confidence")), probabilities=probabilities)
    return answers


def _systemone_answers(body: dict, questions: list[_Question]) -> dict[str, DecisionAnswer]:
    answers, raw_answers = {}, body.get("answers") if isinstance(body.get("answers"), dict) else {}
    for q in questions:
        raw = raw_answers.get(q.name)
        if not isinstance(raw, dict):
            continue
        kind = "predicate" if raw.get("type") == "noul" else str(raw.get("type") or "")
        levels = {str(index): label for index, (label, _description) in enumerate(q.options)}
        raw_p = raw.get("probabilities") if isinstance(raw.get("probabilities"), dict) else {}
        probabilities = {levels.get(str(key), str(key)) if kind == "score" else str(key): float(value)
                         for key, value in raw_p.items() if _number(value) is not None}
        answers[q.name] = DecisionAnswer(
            name=q.name, kind=kind, choice=None if raw.get("choice") is None else str(raw["choice"]),
            probability=_number(raw.get("noul")), score=_number(raw.get("score")),
            confidence=_number(raw.get("confidence")), probabilities=probabilities)
    return answers


def _answers_question(answer: Optional[DecisionAnswer], q: _Question) -> bool:
    """An answer counts only when it is an explicit refusal or the kind asked with an in-range value."""
    if answer is None:
        return False
    # A refusal answers nothing, but any number it carries is still range-checked: a caller must
    # never read an out-of-range confidence from an ok result.
    if not _unit(answer.confidence) or not all(_unit(p) for p in answer.probabilities.values()):
        return False
    if answer.refused:
        return True
    if answer.kind != q.kind:
        return False
    if q.kind == "choice":
        offered = {label for label, _ in q.options}
        return answer.choice in offered and set(answer.probabilities) <= offered
    if q.kind == "predicate":
        return answer.probability is not None and _unit(answer.probability)
    return (answer.score is not None and 0.0 <= answer.score <= len(q.options) - 1
            and set(answer.probabilities) <= {label for label, _ in q.options})


def _primary(answer: DecisionAnswer) -> tuple[str, Optional[float]]:
    if answer.kind == "choice":
        return answer.choice or "", answer.confidence
    if answer.kind == "score" and answer.probabilities:
        label = max(answer.probabilities, key=answer.probabilities.__getitem__)
        return label, answer.confidence if answer.confidence is not None else answer.probabilities[label]
    if answer.kind == "predicate" and answer.probability is not None:
        p = answer.probability
        return ("true" if p >= 0.5 else "false"), answer.confidence if answer.confidence is not None else max(p, 1 - p)
    return "", answer.confidence


def _credential_scope(base: str, key: str) -> str:
    """Copilot's own catalog scope where it applies, else a digest of (base, key); '' without a key."""
    from ouroboros.copilot_model_limits import metadata_scope

    if not key:
        return ""
    return metadata_scope(base, key) or sha256(
        json.dumps([base.rstrip("/"), key], ensure_ascii=False).encode()).hexdigest()


def _metadata_protocol(target: Mapping[str, Any], timeout: float) -> str:
    """Read the route's own model metadata (non-generating GET); cache a found protocol an hour."""
    import httpx
    from ouroboros.net_transport import verify_kwargs

    base, model, key = (str(target.get(name) or "").strip() for name in ("base_url", "resolved_model", "api_key"))
    cache_key = (_credential_scope(base, key), base, model)
    cached = _PROTOCOL_CACHE.get(cache_key)
    if cached and time.monotonic() - cached[0] < _PROTOCOL_CACHE_TTL_SEC:
        return cached[1]
    origin = azure_foundry_origin(base)
    # The catalog's own client policy (environment proxy honoured, owner CA bundle), never a second one.
    with httpx.Client(timeout=timeout, **verify_kwargs()) as client:
        if origin:
            response = client.get(f"{origin}/openai/deployments?api-version={AZURE_DEPLOYMENTS_API_VERSION}",
                                  headers={"api-key": key})
            response.raise_for_status()
            row = next((item for item in response.json().get("data") or [] if item.get("id") == model), {})
            protocol = foundry_decision_protocol(str(row.get("model") or ""))
        else:
            headers = {**dict(target.get("default_headers") or {}), **({"Authorization": f"Bearer {key}"} if key else {})}
            response = client.get(f"{base.rstrip('/')}/models", headers=headers)
            response.raise_for_status()
            protocol = listed_decision_protocol(next(
                (item for item in response.json().get("data") or [] if item.get("id") == model), {}))
    if protocol:
        _PROTOCOL_CACHE[cache_key] = (time.monotonic(), protocol)
    return protocol


def _failure(model: str, protocol: str, error_class: str, started: float, **facts: Any) -> DecisionResult:
    return DecisionResult(ok=False, model=model, protocol=protocol, error_class=error_class,
                          latency_ms=int((time.perf_counter() - started) * 1000), **facts)


def _error_class(exc: BaseException) -> tuple[str, Optional[int]]:
    from ouroboros.llm_attempt import _is_provider_policy_refusal
    from ouroboros.llm_probe import controlled_probe_error
    from ouroboros.usage_accounting import UsageAccountingError

    if _is_provider_policy_refusal(exc):
        return "not_configured", None
    if isinstance(exc, UsageAccountingError):  # budget, attempt limit, Stop/deadline, unpreparable candidate
        return "not_dispatched", None
    facts = controlled_probe_error(exc)
    status = facts.get("status_code")
    if status in {400, 422}:
        return "invalid_request", status
    if isinstance(status, int) and 300 <= status < 400:
        return "redirect_refused", status
    return _PROBE_REASON_CLASSES.get(str(facts.get("error") or ""), "request_failed"), status


def decide(model: str, state: Any, questions: Iterable[Mapping[str, Any]], *,
           images: Iterable[Mapping[str, str]] = (), protocol: str = "",
           abstain_choices: Iterable[str] = ("cannot_tell",),
           timeout: float = DEFAULT_DECISION_TIMEOUT_SEC,
           settings: Optional[Mapping[str, Any]] = None) -> DecisionResult:
    """Ask ``questions`` about ``state`` (text or JSON object, plus optional base64 ``images`` as
    ``{"media_type", "data_base64"}``) of the decision model ``model`` (an ordinary route id).

    A question is ``{"name", "type": "choice"|"predicate"|"score", "instructions"}`` with
    ``choices`` ({value: description} or a list) for choice, ``levels`` (lowest first) for score
    and optional ``criteria`` ({"true", "false"}) for predicate. ``protocol`` overrides metadata
    discovery. Without a bound usage scope the call is attributed to ``system:decide``."""
    import requests
    from ouroboros.llm_routing import resolve_target
    from ouroboros.net_transport import requests_verify_kwargs
    from ouroboros.usage_accounting import (
        UsageScope, current_usage_scope, last_physical_attempt_capture, physical_attempt_limit, usage_scope,
    )

    started = time.perf_counter()
    try:
        parsed = [_question(spec) for spec in questions]
        if not parsed or len({q.name for q in parsed}) != len(parsed):
            raise ValueError("questions need at least one entry and unique names")
        image_list = [{"media_type": str(i["media_type"]), "data_base64": str(i["data_base64"])} for i in images]
        if any(not i["media_type"].startswith("image/") for i in image_list):
            raise ValueError("images need an image/* media_type")
        if not isinstance(state, (str, Mapping)):
            raise ValueError("state is text or a JSON object")
        _text(state)  # a state that cannot be JSON-encoded fails here, before any read or send
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        return _failure(model, protocol, "invalid_question", started)
    try:
        target = resolve_target(model, dict(settings) if settings is not None else None)
        if target.get("provider") != "openai-compatible" or not str(target.get("base_url") or "").strip():
            return _failure(model, protocol, "unsupported_model", started)
        protocol = protocol or _metadata_protocol(target, timeout)
    except Exception as exc:
        error_class, status = _error_class(exc)
        return _failure(model, protocol, error_class, started, status_code=status)
    if protocol not in DECISION_PROTOCOLS:
        return _failure(model, protocol, "unsupported_model", started)
    if image_list and protocol == SYSTEMONE and not azure_foundry_origin(str(target["base_url"])):
        # Observed 2026-12-13: Copilot's /v1/systemone accepts ``assets`` but answers without them
        # (input tokens unchanged, "cannot_tell"); refuse rather than decide without the evidence.
        return _failure(model, protocol, "unsupported_input", started)

    build = _openai_payload if protocol == OPENAI_DECISIONS else _systemone_payload
    payload = build(str(target["resolved_model"]), state, parsed, image_list)
    url = decision_endpoint(str(target["base_url"]), protocol)
    key = str(target.get("api_key") or "")
    headers = {**dict(target.get("default_headers") or {}), "Content-Type": "application/json",
               **({"Authorization": f"Bearer {key}"} if key else {})}

    def send(candidate):
        # No automatic redirect: the evidence goes only to the configured endpoint, as one attempt.
        response = requests.post(url, headers=headers, json=candidate, timeout=float(timeout),
                                 allow_redirects=False, **requests_verify_kwargs())
        if 300 <= response.status_code < 400:
            raise requests.HTTPError(f"{response.status_code} redirect refused", response=response)
        response.raise_for_status()
        return response

    from ouroboros.llm_probe import _accounted_send

    try:
        if current_usage_scope() is None:
            with usage_scope(UsageScope(task_id="system:decide", root_task_id="system:decide", category="decision",
                                        non_task_operation=True, source="decide")), physical_attempt_limit(1):
                response = _accounted_send(target, payload, send, source="decide")
        else:
            response = _accounted_send(target, payload, send, source="decide")
    except Exception as exc:
        capture = getattr(exc, "physical_attempt_capture", None)
        error_class, status = _error_class(exc)
        return _failure(model, protocol, error_class, started, status_code=status,
                        attempt_id=str(getattr(capture, "attempt_id", "") or ""))
    capture = last_physical_attempt_capture()
    attempt_id = str(getattr(capture, "attempt_id", "") or "")
    request_id = next((response.headers[name] for name in ("x-request-id", "apim-request-id", "x-github-request-id")
                       if response.headers.get(name)), "")
    # One decode boundary over the already-read body: anything that is not the shape asked for,
    # including a malformed optional usage, is malformed_response with its custody ids.
    try:
        body = response.json()
        answers = (_openai_answers if protocol == OPENAI_DECISIONS else _systemone_answers)(body, parsed)
        usage = body.get("usage", {})
        if not isinstance(usage, dict) or not all(_answers_question(answers.get(q.name), q) for q in parsed):
            raise ValueError("reply does not answer the questions asked")
    except (ValueError, TypeError, AttributeError, KeyError):
        return _failure(model, protocol, "malformed_response", started, status_code=response.status_code,
                        request_id=request_id, attempt_id=attempt_id)
    ordered = {q.name: answers[q.name] for q in parsed}
    first = ordered[parsed[0].name]
    label, confidence = _primary(first)
    return DecisionResult(
        ok=True, model=str(body.get("model") or target["resolved_model"]), protocol=protocol, label=label,
        confidence=confidence, abstained=first.kind == "choice" and label in set(abstain_choices),
        refused=any(answer.refused for answer in ordered.values()), answers=ordered,
        usage=dict(usage),
        request_id=request_id, attempt_id=attempt_id,
        status_code=response.status_code, latency_ms=int((time.perf_counter() - started) * 1000))


__all__ = ["DEFAULT_DECISION_TIMEOUT_SEC", "DecisionAnswer", "DecisionResult", "SYSTEMONE", "OPENAI_DECISIONS", "decide"]
