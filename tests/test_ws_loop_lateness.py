"""WebSocket disconnect facts and loop-lateness telemetry in ``ouroboros/gateway/ws.py``."""
from __future__ import annotations

import asyncio
import logging

import pytest
from starlette.websockets import WebSocketDisconnect

from ouroboros.gateway import ws


class _EndpointSocket:
    app = None

    def __init__(self, ending: BaseException, fail: bool = False) -> None:
        self.ending = ending
        self.fail = fail
        self.end = asyncio.Event()
        self.sent: list[str] = []
        self.closed: list[int] = []

    async def accept(self):
        return None

    async def receive_text(self):
        await self.end.wait()
        raise self.ending

    async def send_text(self, data: str):
        if self.fail:
            raise RuntimeError("send failed")
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed.append(code)


def _disconnect_lines(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("WebSocket client disconnected")
    ]


def _serve(socket, during=None) -> None:
    async def main():
        task = asyncio.create_task(ws.ws_endpoint(socket))
        while not ws._ws_clients:
            await asyncio.sleep(0)
        if during is not None:
            await during(socket)
        socket.end.set()
        await task

    asyncio.run(main())


@pytest.fixture
def isolated_registry(monkeypatch, caplog):
    monkeypatch.setattr(ws, "_ws_clients", [])
    monkeypatch.setattr(ws, "_ws_stats", {})
    caplog.set_level(logging.INFO, logger=ws.log.name)


def test_watchdog_close_logs_allowlisted_fields_and_drops_extras(isolated_registry, caplog):
    reason = "silent_ms=46012 tick_gap_ms=93004 hidden=1 note=owner-words silent_ms=1 tick_gap_ms=99999999999 x"
    _serve(_EndpointSocket(WebSocketDisconnect(ws.WATCHDOG_CLOSE_CODE, reason)))
    [line] = _disconnect_lines(caplog)
    assert " code=4408 silent_ms=46012 tick_gap_ms=93004 hidden=1 age=" in line
    for dropped in ("note", "owner-words", "99999999999", "silent_ms=1 "):
        assert dropped not in line, line
    assert "last_send=none in_flight=none beat_late_max=0.0s" in line


@pytest.mark.parametrize(("ending", "expected"), [
    (RuntimeError("receive failed"), " code=unknown "),
    (WebSocketDisconnect(1006, "silent_ms=5 hidden=1"), " code=1006 "),
    (WebSocketDisconnect(1005), " code=1005 "),
    (WebSocketDisconnect(True), " code=unknown "),
])
def test_non_watchdog_disconnect_logs_code_or_unknown_without_reason(isolated_registry, caplog, ending, expected):
    _serve(_EndpointSocket(ending))
    [line] = _disconnect_lines(caplog)
    assert expected in line and "silent_ms" not in line and "hidden" not in line, line


def test_disconnect_line_carries_last_send_and_max_loop_lateness(isolated_registry, caplog):
    socket = _EndpointSocket(WebSocketDisconnect(1001))

    async def during(_sock):
        await ws.broadcast_ws({"type": "heartbeat"})
        ws.note_loop_lateness(2.5)
        ws.note_loop_lateness(0.2)

    _serve(socket, during)
    [line] = _disconnect_lines(caplog)
    assert " code=1001 " in line and " last_send=heartbeat:" in line, line
    assert " in_flight=none " in line and " beat_late_max=2.5s" in line, line


def test_writer_failure_and_server_close_causes_in_disconnect_line(isolated_registry, caplog, monkeypatch):
    monkeypatch.setattr("ouroboros.utils.append_jsonl", lambda *a, **kw: True)
    failing = _EndpointSocket(WebSocketDisconnect(1006), fail=True)

    async def broken(_sock):
        await ws.broadcast_ws({"type": "log"})

    _serve(failing, broken)

    restarting = _EndpointSocket(WebSocketDisconnect(1012, "Server restarting"))

    async def restart(_sock):
        await ws.close_all_ws()

    _serve(restarting, restart)

    closing = _EndpointSocket(WebSocketDisconnect(1012, "Server restarting"), fail=True)

    async def close_then_fail(_sock):
        await ws.close_all_ws()
        await ws.broadcast_ws({"type": "log"})

    _serve(closing, close_then_fail)

    first, second, third = _disconnect_lines(caplog)
    assert " code=1006 " in first and first.endswith(" cause=write_error:RuntimeError"), first
    assert restarting.closed == [1012]
    assert " code=1012 " in second and second.endswith(" cause=server_close:1012"), second
    assert third.endswith(" cause=server_close:1012"), "a later write error does not replace the server's close"
