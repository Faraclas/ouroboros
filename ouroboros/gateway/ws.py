"""WebSocket gateway dispatch and broadcast state."""

from __future__ import annotations

import asyncio
import functools
import inspect
import itertools
import json
import logging
import pathlib
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from starlette.websockets import WebSocket, WebSocketDisconnect

from ouroboros import chat_uploads
from ouroboros.asgi_beat import ASGI_BEAT
from ouroboros.config import DATA_DIR
from ouroboros.contracts.chat_id_policy import WEB_UI_CHAT_ID
from ouroboros.gateway._helpers import run_sync_to_completion, settle_to_completion
from ouroboros.utils import json_dumps, utc_now_iso

log = logging.getLogger(__name__)

# The close code of the browser's silence watchdog (``web/modules/ws.js``): an application code
# (RFC 6455 4000-4999) whose reason carries only the fields below, each a bounded integer.
WATCHDOG_CLOSE_CODE = 4408
_WATCHDOG_REASON_FIELDS = {
    "silent_ms": re.compile(r"[0-9]{1,10}"),
    "tick_gap_ms": re.compile(r"[0-9]{1,10}"),
    "hidden": re.compile(r"[01]"),
}
_SERIALS = itertools.count(1)


class _ConnStats:
    """In-memory telemetry for one open WebSocket, reported on its single disconnect line."""

    __slots__ = ("serial", "opened", "sent", "sent_kind", "sending", "beat_late_max", "cause")

    def __init__(self) -> None:
        self.serial = next(_SERIALS)
        self.opened = time.monotonic()
        self.sent: float | None = None
        self.sent_kind = ""
        self.sending: float | None = None
        self.beat_late_max = 0.0
        self.cause = ""


_ws_clients: list[WebSocket] = []
_ws_stats: dict[int, _ConnStats] = {}
_ws_lock = threading.Lock()
_event_loop: asyncio.AbstractEventLoop | None = None


def set_event_loop(loop: asyncio.AbstractEventLoop | None) -> None:
    """Set the server event loop used by ``broadcast_ws_sync``."""
    global _event_loop
    _event_loop = loop


def _chat_attachment_uploads(attachments: Any) -> list[dict]:
    """Resolve EVERY desktop-chat attachment (any type) to a staging spec.

    v6.52.0 (P1, full desktop unify): the paperclip allows multiple files of any
    type. Each references a file already stored by /api/chat/upload under
    data/uploads/, addressed by a validated basename (no traversal); a missing or
    invalid one keeps its ordinal with an empty path (rejected at staging), and
    ``_accept_with_attachments`` binds every spec to its measured identity. The
    returned specs feed ``stage_task_attachments`` in the worker, which routes the
    WHOLE set through the shared artifact_store substrate (images natively + every
    other file via the read_file manifest), so nothing is silently dropped.

    Returns a list of ``{"path": <abs uploads path>, "label": <display>, "mime"}``.
    """
    if not isinstance(attachments, list):
        return []
    import os as _os

    uploads_dir = chat_uploads.uploads_dir(DATA_DIR).resolve(strict=False)
    specs: list[dict] = []
    for ordinal, item in enumerate(attachments):
        if not isinstance(item, dict):
            specs.append({"path": "", "label": f"attachment {ordinal + 1}", "mime": ""})
            continue
        name = _os.path.basename(str(item.get("filename") or "").strip())
        label = str(item.get("display_name") or item.get("label") or name).strip()
        if not name or name in {".", ".."}:
            specs.append({"path": "", "label": label or f"attachment {ordinal + 1}", "mime": str(item.get("mime") or "")})
            continue
        path = (uploads_dir / name).resolve(strict=False)
        try:
            path.relative_to(uploads_dir)
        except ValueError:
            specs.append({"path": "", "label": label or name, "mime": str(item.get("mime") or "")})
            continue
        if not path.is_file():
            specs.append({"path": "", "label": label or name, "mime": str(item.get("mime") or "")})
            continue
        specs.append({"path": str(path), "label": label or name, "mime": str(item.get("mime") or "")})
    return specs


def _accept_with_attachments(bridge: Any, payload: str, send_kwargs: dict, attachments: Any) -> None:
    """Measure a web frame's attachments off the loop, then accept the message.

    The refs ride ``task_metadata["chat_attachments"]`` (the client_surface rail) to
    the canonical writer, which claims them and records them on the inbound row.
    Each model staging spec (one per frame item, in order) carries its ref's measured
    identity, which ``stage_task_attachments`` verifies while copying: a path swapped
    after this measurement stages nothing else. An unavailable ref stages nothing.
    """
    uploads = _chat_attachment_uploads(attachments)
    refs = chat_uploads.refs_for_frame(attachments, DATA_DIR)
    for spec, ref in zip(uploads, refs):
        spec.update({"path": ""} if ref.get("unavailable") else {"size": ref["size"], "sha256": ref["sha256"]})
    send_kwargs["task_metadata"]["chat_attachment_uploads"] = uploads
    send_kwargs["task_metadata"]["chat_attachments"] = refs
    bridge.ui_send(payload, **send_kwargs)


def has_ws_clients() -> bool:
    with _ws_lock:
        return bool(_ws_clients)


def note_loop_lateness(late_sec: float) -> None:
    """On the loop, at every heartbeat (``server_runtime.ws_heartbeat_loop``): each open connection keeps the
    largest ASGI loop lateness it lived through, so a gap survives until its disconnect line reports it."""
    with _ws_lock:
        stats_list = [st for ws in _ws_clients if (st := _ws_stats.get(id(ws))) is not None]
    for stats in stats_list:
        stats.beat_late_max = max(stats.beat_late_max, late_sec)


async def close_all_ws(*, code: int = 1012, reason: str = "Server restarting") -> None:
    """Close every connected browser websocket best-effort; each disconnect line names the server's close."""
    with _ws_lock:
        pairs = [(ws, _ws_stats.get(id(ws))) for ws in _ws_clients]
    for ws, stats in pairs:
        if stats is not None:
            stats.cause = f"server_close:{code}"
        try:
            await ws.close(code=code, reason=reason)
        except Exception:
            pass


async def _send_one(ws: WebSocket, data: str, msg_type: str, stats: _ConnStats | None) -> None:
    if stats is not None:
        stats.sending = time.monotonic()
    try:
        await ws.send_text(data)
    except Exception as exc:
        if stats is not None:
            stats.sending = None
            if not stats.cause:
                stats.cause = f"write_error:{type(exc).__name__[:64]}"
        raise
    if stats is not None:
        stats.sent, stats.sending = time.monotonic(), None
        stats.sent_kind = "heartbeat" if msg_type == "heartbeat" else "other"


_ROOM_FRAMES = frozenset({
    "chat", "typing", "log", "message_annotation", "photo", "video", "document", "links",
    "quiz", "quiz_state", "card", "card_state",
})


def _without_project_thread(msg: dict) -> dict:
    return {k: v for k, v in msg.items() if k != "project_thread"} if "project_thread" in msg else msg


def _classify_room_frame(msg: dict, chat_id: int, unaddressed_task_log: bool) -> dict | None:
    """BLOCKING (registry/state reads): run off the loop. Withhold unless the room is decided."""
    from ouroboros.projects_registry import main_lane_chat, project_thread_partition

    partition = project_thread_partition(DATA_DIR)
    if partition is None:
        # A non-Main id could belong to a reserved Project, including one the
        # browser has never learned. Only the host's positive owner binding proves
        # otherwise (the same attribution execution routing uses); anything else
        # is withheld rather than sent to the shared socket as Main.
        return _without_project_thread(msg) if not unaddressed_task_log and main_lane_chat(chat_id) else None
    return {**msg, "project_thread": True} if chat_id in partition else _without_project_thread(msg)


async def _partition_frame(msg: dict) -> dict | None:
    # Mirror the browser log router: an explicit inner id wins; outer zero with
    # no inner id is the older Main envelope. Leave control/heartbeat alone.
    if msg.get("type") not in _ROOM_FRAMES:
        return msg
    data = msg.get("data") if msg.get("type") == "log" else None
    inner = data if isinstance(data, dict) else {}
    raw_id = inner.get("chat_id", msg.get("chat_id"))
    # Addressless task logs would otherwise use the legacy Main alias. They
    # do not provide the Main evidence an explicitly addressed log carries.
    unaddressed_task_log = "chat_id" not in inner and bool(inner.get("task_id")) and raw_id in (None, 0, "0")
    if raw_id is None:
        raw_id = WEB_UI_CHAT_ID
    try:
        chat_id = int(raw_id)
    except (TypeError, ValueError, OverflowError):
        return None
    if not unaddressed_task_log and chat_id <= WEB_UI_CHAT_ID:
        return _without_project_thread(msg)
    return await asyncio.to_thread(_classify_room_frame, msg, chat_id, unaddressed_task_log)


async def broadcast_ws(msg: dict) -> None:
    """Send a message to all connected WebSocket clients."""
    msg_type = str(msg.get("type", "unknown"))
    with _ws_lock:
        pairs = [(ws, _ws_stats.get(id(ws))) for ws in _ws_clients]
        total_clients = len(pairs)
    if not pairs:
        return
    msg = await _partition_frame(msg)
    if msg is None:
        return
    data = json_dumps(msg, ensure_ascii=False, default=str)
    dead = []
    # WS4: send to all clients CONCURRENTLY — one slow / half-open client no longer
    # head-of-lines the broadcast (and the heartbeat) to every other client.
    results = await asyncio.gather(
        *(_send_one(ws, data, msg_type, stats) for ws, stats in pairs), return_exceptions=True
    )
    for (ws, _stats), result in zip(pairs, results):
        if isinstance(result, BaseException):
            log.info(
                "WebSocket send failed for msg type=%s; dropping client (%s)",
                msg_type,
                type(result).__name__,
            )
            dead.append(ws)
    if dead:
        with _ws_lock:
            for ws in dead:
                try:
                    _ws_clients.remove(ws)
                except ValueError:
                    pass
        try:
            from ouroboros.utils import append_jsonl

            append_jsonl(
                pathlib.Path(DATA_DIR) / "logs" / "events.jsonl",
                {
                    "ts": utc_now_iso(),
                    "type": "broadcast_partial_failure",
                    "msg_type": msg_type,
                    "dead_clients": len(dead),
                    "total_clients": total_clients,
                },
            )
        except Exception:
            log.debug("Failed to emit broadcast_partial_failure event", exc_info=True)


def broadcast_ws_sync(msg: dict) -> bool:
    """Thread-safe sync wrapper for broadcasting. ``True`` when a running server loop took the
    frame; ``False`` in a process without one (a pooled worker) or once the loop stopped."""
    loop = _event_loop
    if loop is None or not loop.is_running():
        # A stopped loop would hold the coroutine without running it (lost, then never
        # awaited at close) and a closed one refuses it: neither gets one built.
        return False
    coro = broadcast_ws(msg)
    try:
        asyncio.run_coroutine_threadsafe(coro, loop)
    except RuntimeError:
        # A loop that closed after the check never schedules the coroutine. The
        # broadcast is deliberately a no-op then, but the coroutine object must
        # still be closed here: dropped un-awaited it emits "coroutine
        # 'broadcast_ws' was never awaited" from whatever code is running when
        # it is collected, blaming an innocent caller for this line.
        coro.close()
        return False
    return True


broadcast_ws_sync._ws_classifies_room_frames = True


async def _dispatch_extension_message(
    websocket: WebSocket,
    msg: dict[str, Any],
    msg_type: str,
) -> bool:
    """Return True when an extension handler owned this message."""
    parsed_ext_type = None
    if isinstance(msg_type, str):
        try:
            from ouroboros.extension_loader import parse_extension_surface_name

            parsed_ext_type = parse_extension_surface_name(msg_type)
        except Exception:
            parsed_ext_type = None
    if not parsed_ext_type:
        return False

    state = None
    try:
        from ouroboros.config import get_skills_repo_path, load_settings
        from ouroboros.extension_loader import (
            extension_name_prefix,
            list_ws_handlers,
            reconcile_extension,
            runtime_state_for_skill_name,
        )
        from ouroboros.skill_peer_inventory import discover_skill_peers

        drive_root = pathlib.Path(
            websocket.app.state.drive_root  # type: ignore[attr-defined]
            if hasattr(websocket.app, "state") and hasattr(websocket.app.state, "drive_root")
            else DATA_DIR
        )
        repo_dir = pathlib.Path(
            websocket.app.state.repo_dir  # type: ignore[attr-defined]
            if hasattr(websocket.app, "state") and hasattr(websocket.app.state, "repo_dir")
            else pathlib.Path(__file__).resolve().parents[2]
        )
        repo_path = get_skills_repo_path()
        handler_spec = list_ws_handlers().get(msg_type)
        skill_name = str((handler_spec or {}).get("skill") or "")
        if not skill_name:
            for skill in await asyncio.to_thread(discover_skill_peers, drive_root, repo_path=repo_path):
                if msg_type.startswith(extension_name_prefix(skill.name)):
                    skill_name = skill.name
                    break
        if not skill_name:
            raise KeyError(msg_type)
        state = await asyncio.to_thread(reconcile_extension, skill_name, drive_root, load_settings, repo_path=repo_path)
        state = {**state, **await asyncio.to_thread(runtime_state_for_skill_name, skill_name, drive_root, repo_path=repo_path)}
        if not state.get("desired_live"):
            await websocket.send_text(json.dumps({"type": "log", "data": {"level": "warning", "message": f"extension WS handler {msg_type!r} is not live: {state.get('reason')}"}}))
            return True
        if state.get("action") == "extension_load_error" or not state.get("live_loaded"):
            await websocket.send_text(json.dumps({"type": "log", "data": {"level": "warning", "message": f"extension WS handler {msg_type!r} failed to go live: {state.get('load_error') or state.get('reason')}"}}))
            return True
        handler_spec = list_ws_handlers().get(msg_type)
    except Exception:
        handler_spec = None

    if handler_spec is None:
        extra = ""
        if isinstance(state, dict) and state.get("action") == "extension_load_error":
            extra = f" (load_error={state.get('load_error')})"
        await websocket.send_text(json.dumps({"type": "log", "data": {"level": "warning", "message": f"no extension WS handler for {msg_type!r}{extra}"}}))
        return True

    if handler_spec.get("out_of_process"):
        try:
            from ouroboros.extension_process_runner import dispatch_extension_ws_subprocess

            result = await asyncio.to_thread(
                dispatch_extension_ws_subprocess,
                handler_spec,
                msg,
                drive_root=drive_root,
                repo_dir=repo_dir,
            )
            if result is not None:
                await websocket.send_text(json.dumps({"type": msg_type + ".reply", "data": result}))
        except Exception as exc:
            await websocket.send_text(json.dumps({"type": "log", "data": {"level": "error", "message": f"extension WS handler {msg_type!r} child failed: {type(exc).__name__}: {exc}"}}))
        return True

    handler = handler_spec.get("handler")
    try:
        from ouroboros.extension_process_runner import disclose_inprocess_extension_dispatch

        disclose_inprocess_extension_dispatch(
            handler_spec,
            drive_root=drive_root,
            surface_kind="ws",
            surface=msg_type,
        )
    except Exception as exc:
        await websocket.send_text(json.dumps({
            "type": "log",
            "data": {
                "level": "error",
                "message": (
                    f"extension WS handler {msg_type!r} model-cost disclosure failed: "
                    f"{type(exc).__name__}: {exc}"
                ),
            },
        }))
        return True
    try:
        # Mirror the HTTP dispatcher: a synchronous in-process handler (and its
        # synchronous barrier wait) runs off the ASGI loop, so one skill's
        # blocking callback never stalls unrelated HTTP and WebSocket work.
        if not callable(handler):
            result = None
        elif inspect.iscoroutinefunction(handler):
            result = await handler(msg)
        else:
            result = await asyncio.to_thread(handler, msg)
        if inspect.iscoroutine(result):
            result = await result
        if result is not None:
            await websocket.send_text(json.dumps({"type": msg_type + ".reply", "data": result}))
    except Exception as exc:
        await websocket.send_text(json.dumps({"type": "log", "data": {"level": "error", "message": f"extension WS handler {msg_type!r} raised: {type(exc).__name__}: {exc}"}}))
    return True


def _initialization_notice(client_message_id: str = "", chat_id: int = 1, *, reason: str = "") -> str:
    """The refusal of this socket's frame; it names that frame so only its Sending settles.
    ``reason`` says in plain words why the message was not saved (no bridge yet: the store is
    still migrating, or the start failed); a refused acceptance keeps the generic sentence."""
    return json.dumps({
        "type": "chat", "chat_id": chat_id,
        "role": "system", "system_type": "initialization_notice",
        "content": reason or "⚠️ System is still initializing. Please wait a moment and try again.",
        "ts": utc_now_iso(),
        **({"client_message_id": client_message_id} if client_message_id else {}),
    })


def _no_bridge_notice(websocket: WebSocket, client_message_id: str, chat_id: int) -> str:
    """The notice for a chat frame that arrived before the dialogue opened."""
    from ouroboros.server_liveness import boot_notice

    return _initialization_notice(client_message_id, chat_id,
                                  reason=boot_notice(getattr(websocket.app, "state", None)))


async def _accept_chat_after(websocket: WebSocket, previous: asyncio.Task | None, accept,
                             client_message_id: str = "", chat_id: int = 1) -> None:
    """Run one chat frame's acceptance once this socket's previous one settled.

    The web acceptance takes the single host's ingress lock and a locked durable
    append (log_chat(require_write=True)); either may wait behind a skill delivery
    scanning retained chat or a slow disk, so it runs off the ASGI loop, and the
    receive loop never awaits it: a command frame on the same socket (Panic,
    Restart) is admitted meanwhile. ``run_sync_to_completion`` keeps custody of
    row → queue → echo; a failure answers the sender with the initialization notice.
    """
    if previous is not None:
        await asyncio.wait((previous,))  # its failure was its own notice
    try:
        await run_sync_to_completion(accept)
    except Exception as exc:
        from ouroboros.store import StoreBusy

        busy = isinstance(exc, StoreBusy) or isinstance(exc.__cause__, StoreBusy)
        reason = "⚠️ Your message was not saved: the dialogue store is busy. Please send it again." if busy else ""
        try:
            await websocket.send_text(_initialization_notice(client_message_id, chat_id, reason=reason))
        except Exception:
            log.debug("WebSocket closed before its chat failure notice", exc_info=True)


def watchdog_reason_fields(reason: Any) -> list[str]:
    """The fields the browser's watchdog puts in its close reason (``silent_ms=<n> tick_gap_ms=<n> hidden=<0|1>``),
    parsed strictly: only those keys, each once, with a bounded integer (``hidden``: 0 or 1). Anything else in the
    reason is dropped, never echoed; the reason itself is at most 123 bytes (RFC 6455)."""
    fields: dict[str, str] = {}
    for token in str(reason or "").split():
        key, sep, value = token.partition("=")
        pattern = _WATCHDOG_REASON_FIELDS.get(key)
        if sep and pattern is not None and key not in fields and pattern.fullmatch(value):
            fields[key] = value
    return [f"{key}={fields[key]}" for key in _WATCHDOG_REASON_FIELDS if key in fields]


def _close_facts(stats: _ConnStats, code: int | None, reason: Any) -> str:
    """One disconnect's facts, in a bounded line: the ASGI close code as received (no code at all is ``unknown``;
    1005 and 1006 stay what they are, never read as an initiator), the watchdog's own fields when the code is
    ours, and what the connection kept: age, last completed send and its kind, the age of a send still awaited,
    the largest loop lateness it lived through (a beat overdue right now included) and a cause only the server knows."""
    now = time.monotonic()
    facts = [f"conn={stats.serial}", f"code={'unknown' if code is None else code}"]
    if code == WATCHDOG_CLOSE_CODE:
        facts += watchdog_reason_fields(reason)
    facts += [
        f"age={now - stats.opened:.1f}s",
        f"last_send={stats.sent_kind}:{now - stats.sent:.1f}s" if stats.sent is not None else "last_send=none",
        f"in_flight={now - stats.sending:.1f}s" if stats.sending is not None else "in_flight=none",
        f"beat_late_max={max(stats.beat_late_max, ASGI_BEAT.overdue(now)):.1f}s",
    ]
    if stats.cause:
        facts.append(f"cause={stats.cause}")
    return " ".join(facts)


def _normalize_origin_host_port(origin: str) -> tuple[str, int] | None:
    """Parse an HTTP(S) Origin header into ``(lowercase_host, effective_port)``."""
    raw = origin.strip()
    if not raw or any(ch.isspace() for ch in raw):
        return None
    parsed = urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.path or parsed.query or parsed.fragment:
        return None
    host = parsed.hostname
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    return host.lower(), (port if port is not None else (443 if scheme == "https" else 80))


def _normalize_host_header(host_header: str, *, default_port: int) -> tuple[str, int] | None:
    """Parse a Host header into ``(lowercase_host, effective_port)``."""
    raw = host_header.strip()
    if not raw or any(ch.isspace() for ch in raw):
        return None
    parsed = urlsplit(f"http://{raw}")
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.path or parsed.query or parsed.fragment:
        return None
    host = parsed.hostname
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    return host.lower(), (port if port is not None else default_port)


def validate_ws_origin(websocket: WebSocket) -> bool:
    """Verify browser WebSocket handshakes originate from the same Host.

    Non-browser clients that omit ``Origin`` remain allowed; any handshake that
    supplies an ``Origin`` header (including ``Origin: null``) must match the
    request ``Host`` header on both hostname and effective port.
    """
    headers = getattr(websocket, "headers", None)
    if headers is None or "origin" not in headers:
        return True
    origin = headers.get("origin") or ""
    origin_pair = _normalize_origin_host_port(origin)
    if origin_pair is None:
        return False
    default_port = 443 if origin.strip().lower().startswith("https://") else 80
    host_pair = _normalize_host_header(headers.get("host") or "", default_port=default_port)
    if host_pair is None:
        return False
    return origin_pair == host_pair


async def ws_endpoint(websocket: WebSocket) -> None:
    if not validate_ws_origin(websocket):
        log.warning(
            "Rejected cross-origin WebSocket handshake on /ws (origin=%r host=%r)",
            websocket.headers.get("origin"),
            websocket.headers.get("host"),
        )
        await websocket.close(code=1008)
        return
    await websocket.accept()
    stats = _ConnStats()
    with _ws_lock:
        _ws_clients.append(websocket)
        _ws_stats[id(websocket)] = stats
        total = len(_ws_clients)
    log.info("WebSocket client connected (total: %d) conn=%d", total, stats.serial)
    # Tail of this socket's chat acceptances: each waits for the one before it,
    # so its chat frames settle in receive order while the loop keeps receiving.
    accepting: asyncio.Task | None = None
    controls: set[asyncio.Task] = set()
    close_code: int | None = None  # the ASGI disconnect's code; None: the loop ended without one
    close_reason = ""
    try:
        while True:
            data = await websocket.receive_text()
            try:
                msg = json.loads(data)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue

            msg_type = str(msg.get("type", "") or "")
            if await _dispatch_extension_message(websocket, msg, msg_type):
                continue

            # Executable gateway ABI (ABI-3, Q7=A): inbound chat/command frames
            # are validated against the derived contract schema at THIS ingress
            # seam only — egress and history replay are never validated.
            if msg_type in ("chat", "command"):
                from ouroboros.gateway.contracts import ChatInbound, CommandInbound
                from ouroboros.gateway.schema import validate_ingress

                schema_errors = validate_ingress(
                    msg, ChatInbound if msg_type == "chat" else CommandInbound)
                if schema_errors:
                    await websocket.send_text(json.dumps({
                        "type": "log",
                        "data": {
                            "level": "warning",
                            "message": ("ingress schema rejected a "
                                        f"{msg_type} message: "
                                        + "; ".join(schema_errors[:5])),
                        },
                    }))
                    continue

            payload = msg.get("content", "") if msg_type == "chat" else msg.get("cmd", "")
            if msg_type in ("chat", "command") and (payload or (msg_type == "chat" and msg.get("attachments"))):

                try:
                    thread_id = int(msg.get("chat_id") or 1) if msg_type == "chat" else 1
                except (TypeError, ValueError):
                    thread_id = 1
                try:
                    from ouroboros.client_surface import normalize_client_surface
                    from supervisor.message_bus import try_get_bridge

                    bridge = try_get_bridge()
                    if str(payload).strip().lower().startswith("/panic"):
                        from ouroboros.panic_source import source_evidence
                        from ouroboros.server_control import request_panic
                        evidence = source_evidence(websocket, "chat_command" if msg_type == "chat" else "web_ui_ws",
                                                   client_surface=msg.get("client_surface"))
                        if request_panic(bridge, payload, evidence=evidence,
                                         startup_owner_command=getattr(websocket.app.state, "startup_owner_command", None)):
                            await websocket.send_text(json.dumps({"type": "panic_accepted"}))
                        else:
                            await websocket.send_text(json.dumps({"type": "log", "data": {
                                "level": "warning", "message": "Panic emergency owner is unavailable."}}))
                        continue  # Never enter ordered chat acceptance or ordinary command admission.
                    if msg_type == "chat":
                        client_surface = normalize_client_surface(msg.get("client_surface"))
                        task_metadata: dict[str, Any] = {
                            "reply_to": msg.get("reply_to", ""),
                        }
                        # Attachment inspection belongs to the ordered acceptance
                        # worker, so this socket can receive Panic during disk I/O.
                        if client_surface is not None:
                            # Sending-surface observables ride task_metadata
                            # through the bus whitelist
                            # nested, reach direct/ephemeral/queued turns, and
                            # land in chat.jsonl at the canonical-row writer.
                            client_surface["received_at"] = utc_now_iso()
                            task_metadata["client_surface"] = client_surface
                        send_kwargs = dict(
                            broadcast=True,
                            sender_session_id=str(msg.get("sender_session_id", "") or ""),
                            client_message_id=str(msg.get("client_message_id", "") or ""),
                            task_metadata=task_metadata,
                            chat_id=thread_id,
                            project_id=str(msg.get("project_id", "") or ""),
                        )
                        if str(payload).strip().lower() == "/restart":
                            from ouroboros.server_control import dispatch_accepted_restart

                            send_kwargs["dispatch"] = functools.partial(
                                dispatch_accepted_restart, bridge,
                                callback=getattr(websocket.app.state, "startup_owner_command", None))
                    else:
                        send_kwargs = {"broadcast": False}
                    if msg_type == "command" and (bridge is None or str(payload).strip().lower() == "/restart"):
                        callback = getattr(websocket.app.state, "startup_owner_command", None)
                        action = callback(payload, send_kwargs=send_kwargs) if callable(callback) else None
                        if action is not None:
                            # A slow checkout cannot hold this socket's Panic behind
                            # Restart. Retain accepted control work through disconnect.
                            control = asyncio.create_task(_accept_chat_after(
                                websocket, None, action, str(send_kwargs.get("client_message_id") or ""), thread_id))
                            controls.add(control)
                            control.add_done_callback(controls.discard)
                            continue
                    if bridge is None:  # the store is still migrating (or the start failed): say so
                        await websocket.send_text(_no_bridge_notice(
                            websocket, str(msg.get("client_message_id") or ""), thread_id))
                        continue
                    if msg_type == "chat":
                        accept = (functools.partial(_accept_with_attachments, bridge, payload, send_kwargs,
                                                    msg["attachments"]) if msg.get("attachments")
                                  else functools.partial(bridge.ui_send, payload, **send_kwargs))
                        accepting = asyncio.create_task(_accept_chat_after(
                            websocket, accepting, accept, send_kwargs["client_message_id"], thread_id))
                    else:
                        bridge.ui_send(payload, **send_kwargs)
                except Exception:
                    await websocket.send_text(_initialization_notice(str(msg.get("client_message_id") or ""), thread_id))
    except WebSocketDisconnect as exc:
        close_code, close_reason = (exc.code if type(exc.code) is int else None), exc.reason
    except Exception as exc:
        log.warning("WebSocket error: %s", exc)
    finally:
        with _ws_lock:
            try:
                _ws_clients.remove(websocket)
            except ValueError:
                pass
            _ws_stats.pop(id(websocket), None)
            total = len(_ws_clients)
        log.info("WebSocket client disconnected (total: %d) %s", total, _close_facts(stats, close_code, close_reason))
        if accepting is not None:
            # Received chat frames keep custody through disconnect or cancellation:
            # the socket task returns only after each settled row → queue → echo.
            await settle_to_completion(accepting)
        if controls:
            await settle_to_completion(asyncio.gather(*controls))


__all__ = [
    "WATCHDOG_CLOSE_CODE",
    "broadcast_ws",
    "broadcast_ws_sync",
    "close_all_ws",
    "has_ws_clients",
    "note_loop_lateness",
    "set_event_loop",
    "watchdog_reason_fields",
    "ws_endpoint",
]
