"""Gateway & Host Service HTTP endpoints for Phase 1 Route to Discord."""

from __future__ import annotations

import logging
import os
from typing import Any, Dict

from starlette.requests import Request
from starlette.responses import JSONResponse

from ouroboros.discord_routing import (
    RouteToDiscordProjectNotFound,
    ack_discord_alerts,
    list_discord_alerts,
    set_route_to_discord,
)
from ouroboros.gateway._helpers import request_drive_root, run_sync_to_completion
from ouroboros.gateway.owner_settings import (
    _owner_audit,
    _owner_update_settings,
    owner_write_guard,
    settings_document_mutation,
    unsaved_error,
)

log = logging.getLogger(__name__)


@owner_write_guard
async def api_owner_route_to_discord(request: Request) -> JSONResponse:
    """``POST /api/owner/route-to-discord``: toggle Main (+ all active projects) or one project."""
    from ouroboros.gateway.settings import _json_body_or_empty, _run_settings_writer

    body = await _json_body_or_empty(request)
    return await _run_settings_writer(_api_owner_route_to_discord_sync, request, body)


def _api_owner_route_to_discord_sync(request: Request, body: Any) -> JSONResponse:
    from ouroboros.gateway.projects import _public_project_row

    if not isinstance(body, dict) or type(body.get("enabled")) is not bool:
        return unsaved_error("'enabled' must be a boolean.", 400, code="route_to_discord_invalid")
    raw_pid = body.get("project_id", "")
    if raw_pid is None:
        raw_pid = ""
    if not isinstance(raw_pid, str):
        return unsaved_error("'project_id' must be a string.", 400, code="route_to_discord_invalid")
    project_id = raw_pid.strip()
    enabled = body["enabled"]
    def _persist_global(value: str) -> None:
        def _apply(current: Dict[str, Any]) -> Dict[str, Any]:
            current["OUROBOROS_ROUTE_TO_DISCORD"] = value
            return current

        with settings_document_mutation():
            _owner_update_settings(_apply, authored_keys=("OUROBOROS_ROUTE_TO_DISCORD",))
            os.environ["OUROBOROS_ROUTE_TO_DISCORD"] = value

    try:
        result = set_route_to_discord(
            request_drive_root(request),
            enabled,
            project_id=project_id,
            broadcast=True,
            persist_global=_persist_global,
        )
    except RouteToDiscordProjectNotFound as exc:
        return unsaved_error(str(exc), 404, code="project_unavailable")
    except ValueError as exc:
        return unsaved_error(str(exc), 400, code="route_to_discord_invalid")
    if isinstance(result.get("project"), dict):
        result = {**result, "project": _public_project_row(result["project"])}
    _owner_audit(request, "route_to_discord", {"project_id": project_id, "enabled": enabled})
    return JSONResponse({"ok": True, **result})


async def api_host_discord_alerts(request: Request) -> JSONResponse:
    """Host Service ``GET``/``POST /chat/discord-alerts`` for ``discord-presence``."""
    from ouroboros.gateway import host_service as host

    ctx = request.app.state.host_service_context
    try:
        skill, token = await host._authenticated(ctx, request.headers.get("x-skill-token", ""), "inject_chat")
        await host._bounded_host_read(ctx, lambda: ctx.require_permission(skill, token, "presence"))
    except host.HostServiceAuthError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)
    if not ctx.rate_limiter.allow(f"{skill}:discord_alerts"):
        return JSONResponse({"ok": False, "error": "rate limit exceeded"}, status_code=429)

    if request.method == "GET":
        try:
            after = int(request.query_params.get("after", "0"))
            limit = int(request.query_params.get("limit", "50"))
            if after < 0 or not 1 <= limit <= 100:
                raise ValueError("after must be >= 0 and limit must be 1..100")
            include_acked = request.query_params.get("include_acked") == "1"
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        try:
            page = await host._bounded_host_read(
                ctx,
                lambda: list_discord_alerts(ctx.data_dir, after=after, limit=limit, include_acked=include_acked),
            )
            return JSONResponse({"ok": True, **page})
        except Exception as exc:
            log.debug("Host service discord-alerts read failed", exc_info=True)
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "request body must be a JSON object"}, status_code=400)
    raw_ids: Any = body.get("ack")
    if raw_ids is None:
        raw_ids = body.get("alert_ids")
    if raw_ids is None and "alert_id" in body:
        raw_ids = [body.get("alert_id")]
    if not isinstance(raw_ids, list) or not raw_ids or any(not isinstance(x, str) or not x.strip() for x in raw_ids):
        return JSONResponse(
            {"ok": False, "error": "ack/alert_ids must be a non-empty list of alert_id strings"},
            status_code=400,
        )
    try:
        acked = await run_sync_to_completion(ack_discord_alerts, ctx.data_dir, raw_ids)
        return JSONResponse({"ok": True, "acked": acked})
    except Exception as exc:
        log.debug("Host service discord-alerts ack failed", exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)


__all__ = ["api_host_discord_alerts", "api_owner_route_to_discord"]
