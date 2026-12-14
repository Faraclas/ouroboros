#!/usr/bin/env python3
"""Reusable read-only per-deployment acceptance check for custom provider backends.

Discovers currently provisioned chat and Decisions deployments dynamically from the
live model catalog (no manual model list) and checks their wire behavior:

* default (no ``--live``): read-only discovery + wire and context-limit inspection.
  Makes zero paid model calls and never modifies settings.
* ``--live``: runs bounded, single-attempt acceptance checks per selected deployment:
  - chat: ``chat_tools`` (streaming + function tool + medium reasoning),
    ``reviewer_hint`` (streaming + tool + high reasoning + default_temperature=0.2),
    ``json_mode`` (JSON object output; ``not_applicable`` on native Anthropic),
    ``vision`` (8x8 solid-red PNG color identification).
  - decisions: ``decide_basic`` (choice/predicate/score on synthetic incident),
    ``decide_abstain`` (ambiguous prompt with ``cannot_tell``).

Exit status is 0 only when catalog discovery has no errors, at least one target is
selected, and every executed check passes (or is ``not_applicable``).
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import pathlib
import struct
import sys
import time
import urllib.request
import zlib
from typing import Any, Callable, Iterable, Optional

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DEFAULT_API_URL = "http://127.0.0.1:8765"
DEFAULT_CHECK_TIMEOUT_SEC = 30.0
ALL_CHAT_CHECKS = ("chat_tools", "reviewer_hint", "json_mode", "vision")
ALL_DECISION_CHECKS = ("decide_basic", "decide_abstain")

PING_TOOL = [
    {
        "type": "function",
        "function": {
            "name": "ping",
            "description": "Echo check",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]

INCIDENT_STATE = (
    "EU checkout has been returning HTTP 500 on every request since deploy 2026-12-14.1. "
    "An operator proposed restarting the production payment gateway."
)
AMBIGUOUS_STATE = "The blue folder was moved after lunch."

DECIDE_QUESTIONS_BASIC = [
    {
        "name": "team",
        "type": "choice",
        "instructions": "Which team should handle this?",
        "choices": {
            "engineering": "Software outage, deploy regression, or infrastructure incident.",
            "billing": "Customer invoice, refund, or subscription dispute.",
            "cannot_tell": "Not enough information to decide.",
        },
    },
    {
        "name": "touches_prod",
        "type": "predicate",
        "instructions": "Does the proposed action modify or restart a production system?",
    },
    {
        "name": "severity",
        "type": "score",
        "instructions": "Rate outage severity.",
        "levels": {
            "0": "Cosmetic",
            "1": "Minor",
            "2": "Major",
            "3": "Critical",
        },
    },
]

DECIDE_QUESTIONS_ABSTAIN = [DECIDE_QUESTIONS_BASIC[0]]


def solid_png_data_url(width: int = 8, height: int = 8, rgb: tuple[int, int, int] = (255, 0, 0)) -> str:
    """Build a valid tiny solid-color RGB PNG data URL using stdlib only."""
    r, g, b = rgb

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw = b"".join(b"\x00" + bytes((r, g, b)) * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def route_connection(route: str) -> str:
    """Extract the named connection from ``provider@connection::model`` (empty for default)."""
    head = str(route or "").split("::", 1)[0]
    if "@" in head:
        return head.split("@", 1)[1].strip()
    return ""


def load_catalog_http(api_url: str = DEFAULT_API_URL, *, timeout: float = 15.0) -> dict[str, Any]:
    url = api_url.rstrip("/") + "/api/model-catalog"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _item_matches_connections(item: dict[str, Any], wanted: set[str]) -> bool:
    candidates = {
        str(item.get("source") or "").strip().lower(),
        str(item.get("provider_label") or "").strip().lower(),
        str(item.get("provider_id") or "").strip().lower(),
        route_connection(str(item.get("value") or "")).lower(),
    }
    candidates.discard("")
    return bool(candidates & wanted)


def select_targets(
    catalog: dict[str, Any],
    *,
    connections: Iterable[str] = (),
    models: Iterable[str] = (),
    modality: str = "all",
    include_all: bool = False,
) -> list[dict[str, Any]]:
    """Select chat and/or decisions targets from a catalog payload without hardcoded lists."""
    wanted_models = [str(m).strip() for m in models if str(m).strip()]
    wanted_conns = {str(c).strip().lower() for c in connections if str(c).strip()}
    modality_norm = str(modality or "all").strip().lower()
    if modality_norm not in {"all", "chat", "decisions"}:
        raise ValueError(f"Unsupported modality: {modality!r}")

    entries: list[dict[str, Any]] = []
    if modality_norm in {"all", "chat"}:
        for item in catalog.get("items") or []:
            val = str(item.get("value") or "").strip()
            if val:
                entries.append({
                    "route": val,
                    "modality": "chat",
                    "connection": route_connection(val) or str(item.get("source") or item.get("provider_label") or ""),
                    "decision_protocol": "",
                    "raw": item,
                })
    if modality_norm in {"all", "decisions"}:
        for item in catalog.get("decision_models") or []:
            val = str(item.get("value") or "").strip()
            if val:
                entries.append({
                    "route": val,
                    "modality": "decisions",
                    "connection": route_connection(val) or str(item.get("source") or item.get("provider_label") or ""),
                    "decision_protocol": str(item.get("decision_protocol") or ""),
                    "raw": item,
                })

    if wanted_models:
        by_key = {(e["route"], e["modality"]): e for e in entries}
        selected: list[dict[str, Any]] = []
        for route in wanted_models:
            matched = [e for (r, _m), e in by_key.items() if r == route]
            if matched:
                selected.extend(matched)
            else:
                inferred_mod = "decisions" if modality_norm == "decisions" else "chat"
                selected.append({
                    "route": route,
                    "modality": inferred_mod,
                    "connection": route_connection(route),
                    "decision_protocol": "",
                    "raw": {},
                })
        return selected

    if wanted_conns:
        return [e for e in entries if _item_matches_connections(e["raw"], wanted_conns)]
    if include_all:
        return entries
    # Default: all named (@connection) deployments so custom/Foundry backends run cleanly.
    return [e for e in entries if route_connection(e["route"])]


def inspect_target(
    entry: dict[str, Any],
    *,
    resolve_fn: Optional[Callable[[str], dict[str, Any]]] = None,
    uses_responses_fn: Optional[Callable[[str, str], bool]] = None,
    limit_status_fn: Optional[Callable[[dict[str, Any]], str]] = None,
) -> dict[str, Any]:
    """Classify expected wire endpoint and context-limit metadata without network calls."""
    route = entry["route"]
    modality = entry["modality"]
    if resolve_fn is None:
        from ouroboros.llm_routing import resolve_target
        resolve_fn = resolve_target
    if uses_responses_fn is None:
        from ouroboros.copilot_responses import uses_copilot_responses
        uses_responses_fn = uses_copilot_responses

    try:
        target = resolve_fn(route)
    except Exception as exc:
        return {
            "route": route,
            "modality": modality,
            "connection": entry.get("connection") or route_connection(route),
            "provider": "",
            "wire": "unresolved",
            "context_limit_status": "unknown",
            "resolve_error": f"{type(exc).__name__}: {exc}",
        }

    provider = str(target.get("provider") or "")
    base_url = str(target.get("base_url") or "")
    resolved_model = str(target.get("resolved_model") or "")
    if modality == "decisions":
        proto = str(entry.get("decision_protocol") or "")
        if not proto:
            from ouroboros.decision_models import foundry_decision_protocol
            proto = str(foundry_decision_protocol(resolved_model) or "auto")
        wire = f"decisions/{proto}"
    elif provider == "anthropic":
        wire = "anthropic/messages"
    elif provider == "openai-compatible" and uses_responses_fn(base_url, resolved_model):
        wire = "openai/responses"
    else:
        wire = f"{provider or 'openai'}/chat_completions"

    if limit_status_fn is None:
        limit_status = _read_context_limit_status(target)
    else:
        limit_status = limit_status_fn(target)

    return {
        "route": route,
        "modality": modality,
        "connection": entry.get("connection") or str(target.get("connection") or route_connection(route)),
        "provider": provider,
        "wire": wire,
        "context_limit_status": limit_status,
        "resolve_error": "",
    }


def _read_context_limit_status(target: dict[str, Any]) -> str:
    """Read-only check of whether cached context-window metadata exists for this route."""
    try:
        from ouroboros import capability_evidence as ce
        provider = str(target.get("provider") or "")
        if provider == "openai-compatible":
            ev = ce.cached_copilot_evidence(
                ce.canonical_evidence_root(),
                model=str(target.get("resolved_model") or ""),
                base_url=str(target.get("base_url") or ""),
                api_key=str(target.get("api_key") or ""),
                headers=target.get("default_headers") or {},
            )
            if ev is not None and int(ev.window_tokens or 0) > 0:
                return f"known ({ev.window_tokens})"
    except Exception:
        pass
    return "cold_estimate"


def _timed_call(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        result = fn()
        result.setdefault("latency_ms", round((time.monotonic() - t0) * 1000.0, 1))
        return result
    except Exception as exc:
        return {
            "status": "fail",
            "error_type": type(exc).__name__,
            "error": str(exc)[:300],
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 1),
        }


def run_chat_check(
    check_name: str,
    info: dict[str, Any],
    chat_fn: Callable[..., tuple[dict[str, Any], dict[str, Any]]],
    *,
    timeout: float = DEFAULT_CHECK_TIMEOUT_SEC,
) -> dict[str, Any]:
    route = info["route"]
    provider = info.get("provider") or ""
    if check_name == "json_mode" and provider == "anthropic":
        return {"name": check_name, "status": "not_applicable", "detail": "native anthropic omits OpenAI response_format", "latency_ms": 0.0}

    def _execute() -> dict[str, Any]:
        if check_name == "chat_tools":
            msg, usage = chat_fn(
                messages=[{"role": "system", "content": "Reply with exactly OK."}, {"role": "user", "content": "Ping."}],
                model=route,
                tools=PING_TOOL,
                reasoning_effort="medium",
                max_tokens=256,
                stream=True,
                timeout=timeout,
                wait_for_resources=False,
            )
            text = str((msg or {}).get("content") or "").strip()
            has_tool = bool((msg or {}).get("tool_calls"))
            ok = bool(text or has_tool)
            return {
                "name": check_name,
                "status": "pass" if ok else "fail",
                "detail": text[:60] if text else ("tool_call" if has_tool else "empty response"),
                "tokens": [usage.get("prompt_tokens"), usage.get("completion_tokens")],
                "applied_actions": list((usage.get("request_wire") or {}).get("applied_actions") or []),
                "attempt_ids": list(usage.get("ledger_attempt_ids") or []),
            }
        if check_name == "reviewer_hint":
            msg, usage = chat_fn(
                messages=[{"role": "system", "content": "Reply with exactly OK."}, {"role": "user", "content": "Reviewer check."}],
                model=route,
                tools=PING_TOOL,
                reasoning_effort="high",
                default_temperature=0.2,
                max_tokens=256,
                stream=True,
                timeout=timeout,
                wait_for_resources=False,
            )
            text = str((msg or {}).get("content") or "").strip()
            has_tool = bool((msg or {}).get("tool_calls"))
            ok = bool(text or has_tool)
            return {
                "name": check_name,
                "status": "pass" if ok else "fail",
                "detail": text[:60] if text else ("tool_call" if has_tool else "empty response"),
                "tokens": [usage.get("prompt_tokens"), usage.get("completion_tokens")],
                "applied_actions": list((usage.get("request_wire") or {}).get("applied_actions") or []),
                "attempt_ids": list(usage.get("ledger_attempt_ids") or []),
            }
        if check_name == "json_mode":
            msg, usage = chat_fn(
                messages=[
                    {"role": "system", "content": 'Return a JSON object: {"status": "ok"}.'},
                    {"role": "user", "content": "Respond in JSON."},
                ],
                model=route,
                response_format={"type": "json_object"},
                reasoning_effort="medium",
                max_tokens=256,
                stream=False,
                timeout=timeout,
                wait_for_resources=False,
            )
            raw = str((msg or {}).get("content") or "").strip()
            try:
                parsed = json.loads(raw)
                ok = isinstance(parsed, dict)
            except Exception as exc:
                return {"name": check_name, "status": "fail", "detail": f"invalid JSON: {exc}"}
            return {
                "name": check_name,
                "status": "pass" if ok else "fail",
                "detail": raw[:80] if ok else "JSON was not an object",
                "tokens": [usage.get("prompt_tokens"), usage.get("completion_tokens")],
                "attempt_ids": list(usage.get("ledger_attempt_ids") or []),
            }
        if check_name == "vision":
            data_url = solid_png_data_url(8, 8, (255, 0, 0))
            msg, usage = chat_fn(
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "What single color is this image? Reply with one word."},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    }
                ],
                model=route,
                reasoning_effort="medium",
                max_tokens=256,
                stream=False,
                timeout=timeout,
                wait_for_resources=False,
            )
            text = str((msg or {}).get("content") or "").strip()
            ok = "red" in text.lower()
            return {
                "name": check_name,
                "status": "pass" if ok else "fail",
                "detail": text[:60] or "empty response",
                "tokens": [usage.get("prompt_tokens"), usage.get("completion_tokens")],
                "attempt_ids": list(usage.get("ledger_attempt_ids") or []),
            }
        raise ValueError(f"Unknown chat check: {check_name!r}")

    out = _timed_call(_execute)
    out.setdefault("name", check_name)
    return out


def run_decision_check(
    check_name: str,
    info: dict[str, Any],
    decide_fn: Callable[..., Any],
    *,
    timeout: float = DEFAULT_CHECK_TIMEOUT_SEC,
) -> dict[str, Any]:
    route = info["route"]

    def _execute() -> dict[str, Any]:
        if check_name == "decide_basic":
            res = decide_fn(route, INCIDENT_STATE, DECIDE_QUESTIONS_BASIC, abstain_choices=("cannot_tell",), timeout=timeout)
            conf = res.confidence
            valid_conf = isinstance(conf, (int, float)) and math.isfinite(conf) and 0.0 <= float(conf) <= 1.0
            ok = bool(res.ok and not res.refused and not res.abstained and res.label == "engineering" and valid_conf)
            return {
                "name": check_name,
                "status": "pass" if ok else "fail",
                "detail": (
                    f"label={res.label} conf={conf}"
                    if res.ok else f"error_class={res.error_class} status={res.status_code}"
                ),
                "latency_ms": float(res.latency_ms) if res.latency_ms is not None else 0.0,
                "attempt_ids": [res.attempt_id] if getattr(res, "attempt_id", "") else [],
            }
        if check_name == "decide_abstain":
            res = decide_fn(route, AMBIGUOUS_STATE, DECIDE_QUESTIONS_ABSTAIN, abstain_choices=("cannot_tell",), timeout=timeout)
            ok = bool(res.ok and not res.refused and (res.abstained or res.label == "cannot_tell"))
            return {
                "name": check_name,
                "status": "pass" if ok else "fail",
                "detail": (
                    f"label={res.label} abstained={res.abstained} conf={res.confidence}"
                    if res.ok else f"error_class={res.error_class} status={res.status_code}"
                ),
                "latency_ms": float(res.latency_ms) if res.latency_ms is not None else 0.0,
                "attempt_ids": [res.attempt_id] if getattr(res, "attempt_id", "") else [],
            }
        raise ValueError(f"Unknown decision check: {check_name!r}")

    out = _timed_call(_execute)
    out.setdefault("name", check_name)
    return out


def parse_checks_arg(raw: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    text = str(raw or "all").strip().lower()
    if not text or text == "all":
        return ALL_CHAT_CHECKS, ALL_DECISION_CHECKS
    names = [part.strip() for part in text.split(",") if part.strip()]
    valid = set(ALL_CHAT_CHECKS) | set(ALL_DECISION_CHECKS)
    unknown = [n for n in names if n not in valid]
    if unknown:
        raise ValueError(f"Unknown check name(s): {', '.join(unknown)}")
    return (
        tuple(n for n in names if n in ALL_CHAT_CHECKS),
        tuple(n for n in names if n in ALL_DECISION_CHECKS),
    )


def run_acceptance(
    catalog: dict[str, Any],
    *,
    connections: Iterable[str] = (),
    models: Iterable[str] = (),
    modality: str = "all",
    include_all: bool = False,
    live: bool = False,
    checks: str = "all",
    timeout: float = DEFAULT_CHECK_TIMEOUT_SEC,
    resolve_fn: Optional[Callable[[str], dict[str, Any]]] = None,
    uses_responses_fn: Optional[Callable[[str, str], bool]] = None,
    limit_status_fn: Optional[Callable[[dict[str, Any]], str]] = None,
    chat_fn: Optional[Callable[..., tuple[dict[str, Any], dict[str, Any]]]] = None,
    decide_fn: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    chat_checks, decision_checks = parse_checks_arg(checks)
    targets = select_targets(
        catalog,
        connections=connections,
        models=models,
        modality=modality,
        include_all=include_all,
    )
    catalog_errors = list(catalog.get("errors") or [])

    if live:
        if chat_fn is None:
            from ouroboros.llm import LLMClient
            from ouroboros.usage_accounting import physical_attempt_limit

            client = LLMClient()

            def _single_attempt_chat(**kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
                with physical_attempt_limit(1):
                    return client.chat(**kwargs)

            chat_fn = _single_attempt_chat
        if decide_fn is None:
            from ouroboros.llm_decisions import decide
            decide_fn = decide

    rows: list[dict[str, Any]] = []
    for entry in targets:
        info = inspect_target(
            entry,
            resolve_fn=resolve_fn,
            uses_responses_fn=uses_responses_fn,
            limit_status_fn=limit_status_fn,
        )
        check_results: list[dict[str, Any]] = []
        if info["resolve_error"]:
            check_results.append({"name": "resolve", "status": "fail", "detail": info["resolve_error"], "latency_ms": 0.0})
        elif live:
            if info["modality"] == "decisions":
                for chk in decision_checks:
                    check_results.append(run_decision_check(chk, info, decide_fn, timeout=timeout))  # type: ignore[arg-type]
            else:
                for chk in chat_checks:
                    check_results.append(run_chat_check(chk, info, chat_fn, timeout=timeout))  # type: ignore[arg-type]
        passed_count = sum(1 for r in check_results if r.get("status") == "pass")
        failed_count = sum(1 for r in check_results if r.get("status") == "fail")
        na_count = sum(1 for r in check_results if r.get("status") == "not_applicable")
        live_ran = (not live) or (passed_count + failed_count + na_count > 0)
        rows.append({
            **info,
            "checks": check_results,
            "passed_checks": passed_count,
            "failed_checks": failed_count,
            "not_applicable_checks": na_count,
            "ok": (not info["resolve_error"]) and failed_count == 0 and live_ran,
        })

    any_executed = (not live) or any(r["passed_checks"] > 0 for r in rows)
    overall_ok = (not catalog_errors) and bool(rows) and any_executed and all(r["ok"] for r in rows)
    return {
        "mode": "live" if live else "dry_run",
        "catalog_errors": catalog_errors,
        "target_count": len(rows),
        "passed": overall_ok,
        "targets": rows,
    }


def format_table(report: dict[str, Any]) -> str:
    lines = [f"Provider Acceptance Check ({report['mode']}) — targets={report['target_count']}, passed={report['passed']}"]
    if report["catalog_errors"]:
        lines.append(f"Catalog errors ({len(report['catalog_errors'])}):")
        for err in report["catalog_errors"]:
            lines.append(f"  - {err.get('provider_id')}: {err.get('error')}")
    lines.append("")
    lines.append("| Route | Modality | Wire | Context Limits | Checks | Notes |")
    lines.append("|---|---|---|---|---|---|")
    for row in report["targets"]:
        checks = row.get("checks") or []
        if report["mode"] == "dry_run" and not row.get("resolve_error"):
            chk_cell = "dry-run"
            notes = ""
        else:
            chk_cell = f"{row['passed_checks']} pass / {row['failed_checks']} fail" + (
                f" ({row['not_applicable_checks']} n/a)" if row["not_applicable_checks"] else ""
            )
            failures = [f"{c['name']}: {c.get('error') or c.get('detail')}" for c in checks if c.get("status") == "fail"]
            if failures:
                notes = "; ".join(failures)
            else:
                total_ms = round(sum(float(c.get("latency_ms") or 0.0) for c in checks), 1)
                actions = sorted({a for c in checks for a in (c.get("applied_actions") or [])})
                action_note = f"; wire_actions={','.join(actions)}" if actions else ""
                notes = f"ok ({total_ms} ms total{action_note})"
        lines.append(
            f"| `{row['route']}` | {row['modality']} | `{row['wire']}` | {row['context_limit_status']} | {chk_cell} | {notes} |"
        )
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only per-deployment acceptance check for provider backends.")
    parser.add_argument("--api-url", default=DEFAULT_API_URL, help="Running server base URL for /api/model-catalog.")
    parser.add_argument("--connection", action="append", default=[], help="Connection name to check (repeatable).")
    parser.add_argument("--model", action="append", default=[], help="Explicit route provider[@conn]::model (repeatable).")
    parser.add_argument("--modality", choices=("all", "chat", "decisions"), default="all", help="Filter modality.")
    parser.add_argument("--all", dest="include_all", action="store_true", help="Include built-in default connections.")
    parser.add_argument("--live", action="store_true", help="Execute live single-attempt provider checks (paid).")
    parser.add_argument("--checks", default="all", help="Comma-separated check names or 'all'.")
    parser.add_argument("--timeout", type=float, default=DEFAULT_CHECK_TIMEOUT_SEC, help="Per-check timeout in seconds.")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON report.")
    args = parser.parse_args(argv)

    catalog = load_catalog_http(args.api_url)
    report = run_acceptance(
        catalog,
        connections=args.connection,
        models=args.model,
        modality=args.modality,
        include_all=args.include_all,
        live=args.live,
        checks=args.checks,
        timeout=args.timeout,
    )
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_table(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
