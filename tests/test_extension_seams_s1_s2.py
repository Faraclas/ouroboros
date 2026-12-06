"""Focused tests for WI-1: Seam S1 (project.action + open.window), Seam S2
(register_companion_ws + /api/extensions/{skill}/ws/{name:path}), and WebSocket
Origin == Host validation on /ws and extension WS routes."""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import tempfile
import threading
from types import SimpleNamespace

import pytest
import websockets
from starlette.applications import Starlette
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from ouroboros import extension_loader
from ouroboros.contracts.plugin_api import ExtensionRegistrationError
from ouroboros.extension_child_catalog import _stage_out_of_process_surfaces
from ouroboros.extension_contributions import project_contributions
from ouroboros.extension_ui_validation import (
    CONTRIBUTION_PLACEMENTS,
    CONTRIBUTION_VERBS,
    validate_contributions,
)
from ouroboros.gateway.router import collect_routes
from ouroboros.gateway.ws import validate_ws_origin, ws_endpoint
from ouroboros.skill_loader import (
    SkillReviewState,
    load_skill,
    save_enabled,
    save_review_state,
    save_skill_grants,
)
from tests._extension_loader_shared import _clear_loader_state  # noqa: F401


def _manifest(entries: list[dict], *, is_extension: bool = True, permissions: tuple[str, ...] = ()) -> SimpleNamespace:
    return SimpleNamespace(
        name="Sample Extension",
        contributes=entries,
        permissions=list(permissions),
        raw_extra={},
        is_extension=lambda: is_extension,
    )


def _install_extension(
    tmp_path: pathlib.Path,
    name: str,
    *,
    permissions: list[str],
    plugin_src: str,
    contributes: list[dict] | None = None,
    companion_processes: list[dict] | None = None,
    enabled: bool = True,
    reviewed: bool = True,
) -> object:
    skill_dir = tmp_path / "skills" / "native" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / ".seed-origin").write_text("test seed", encoding="utf-8")
    manifest: dict = {
        "name": f"Display {name}",
        "type": "extension",
        "entry": "plugin.py",
        "plugin_api": "2.1",
        "permissions": permissions,
    }
    if contributes is not None:
        manifest["contributes"] = contributes
    if companion_processes is not None:
        manifest["companion_processes"] = companion_processes
    (skill_dir / "skill.json").write_text(json.dumps(manifest), encoding="utf-8")
    (skill_dir / "plugin.py").write_text(plugin_src, encoding="utf-8")
    loaded = load_skill(skill_dir, tmp_path)
    save_enabled(tmp_path, name, enabled)
    if reviewed:
        save_review_state(
            tmp_path,
            name,
            SkillReviewState(status="clean", content_hash=loaded.content_hash),
        )
    if permissions:
        save_skill_grants(
            tmp_path,
            name,
            [],
            content_hash=loaded.content_hash,
            requested_keys=[],
            requested_permissions=permissions,
            granted_permissions=permissions,
        )
    return load_skill(skill_dir, tmp_path)


def _make_client(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr("ouroboros.config.get_skills_repo_path", lambda: "")
    app = Starlette(routes=collect_routes(data_dir=tmp_path))
    app.state.drive_root = tmp_path
    app.state.repo_dir = tmp_path
    return TestClient(app)


# ---------------------------------------------------------------------------
# Seam S1: project.action + open.window
# ---------------------------------------------------------------------------


def test_s1_validation_and_projection_accept_project_action_open_window():
    assert "project.action" in CONTRIBUTION_PLACEMENTS
    assert "open.window" in CONTRIBUTION_VERBS

    entry = {
        "id": "open-tool",
        "placement": "project.action",
        "label": "Open Tool",
        "title": "Open external project view in a new window",
        "icon": "sparkle",
        "order": 10,
        "action": {"verb": "open.window", "route": "app/index.html"},
    }
    clean, problems = validate_contributions(_manifest([entry]))
    assert problems == []
    assert len(clean) == 1
    assert clean[0]["placement"] == "project.action"
    assert clean[0]["action"] == {"verb": "open.window", "route": "app/index.html"}

    projected = project_contributions("sample-ext", clean, "rev123", "Sample Ext")
    assert len(projected) == 1
    assert projected[0]["key"] == "sample-ext:open-tool"
    assert projected[0]["placement"] == "project.action"
    assert projected[0]["action"] == {
        "verb": "open.window",
        "url": "/api/extensions/sample-ext/app/index.html",
    }
    assert projected[0]["route_url"] == "/api/extensions/sample-ext/app/index.html"


@pytest.mark.parametrize(
    "bad_entry",
    [
        {
            "id": "missing-route",
            "placement": "project.action",
            "label": "Open",
            "action": {"verb": "open.window"},
        },
        {
            "id": "traversal-route",
            "placement": "project.action",
            "label": "Open",
            "action": {"verb": "open.window", "route": "../secret"},
        },
        {
            "id": "query-in-route",
            "placement": "project.action",
            "label": "Open",
            "action": {"verb": "open.window", "route": "app?x=1"},
        },
        {
            "id": "extra-action-field",
            "placement": "project.action",
            "label": "Open",
            "action": {"verb": "open.window", "route": "app", "text": "nope"},
        },
        {
            "id": "source-not-allowed",
            "placement": "project.action",
            "label": "Open",
            "action": {"verb": "open.window", "route": "app"},
            "source": {"route": "feed", "refresh_s": 30},
        },
    ],
)
def test_s1_validation_rejects_malformed_open_window_or_project_action(bad_entry):
    clean, problems = validate_contributions(_manifest([bad_entry]))
    assert clean == []
    assert len(problems) == 1


def test_s1_live_contributions_endpoint_projects_project_action(tmp_path, monkeypatch):
    monkeypatch.setenv("OUROBOROS_REVIEW_ENFORCEMENT", "blocking")
    _install_extension(
        tmp_path,
        "demo-launcher",
        permissions=["route"],
        plugin_src="def register(api):\n    api.register_route('app', lambda req: {'ok': True})\n",
        contributes=[
            {
                "id": "launch",
                "placement": "project.action",
                "label": "Launch View",
                "title": "Open in new window",
                "action": {"verb": "open.window", "route": "app"},
            }
        ],
    )
    extension_loader.reconcile_extension("demo-launcher", tmp_path, lambda: {}, repo_path="")
    client = _make_client(tmp_path, monkeypatch)
    resp = client.get("/api/ui/contributions")
    assert resp.status_code == 200
    rows = resp.json()["contributions"]
    match = [r for r in rows if r["key"] == "demo-launcher:launch"]
    assert len(match) == 1
    assert match[0]["placement"] == "project.action"
    assert match[0]["action"] == {"verb": "open.window", "url": "/api/extensions/demo-launcher/app"}


# ---------------------------------------------------------------------------
# Seam S2: register_companion_ws + WS /api/extensions/{skill}/ws/{name:path}
# ---------------------------------------------------------------------------


def _make_plugin_api(tmp_path: pathlib.Path, *, permissions=("route", "companion_process")):
    cfg = extension_loader._PluginAPIConfig(
        skill_name="ws-demo",
        permissions=permissions,
        env_allowlist=(),
        state_dir=tmp_path / "state",
        settings_reader=lambda: {},
        drive_root=tmp_path,
    )
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    return extension_loader.PluginAPIImpl(cfg)


def test_s2_register_companion_ws_permissions_and_path_validation(tmp_path):
    api_no_comp = _make_plugin_api(tmp_path, permissions=("route",))
    with pytest.raises(ExtensionRegistrationError, match="companion_process"):
        api_no_comp.register_companion_ws("pty", socket_path="daemon.sock")

    api_no_route = _make_plugin_api(tmp_path, permissions=("companion_process",))
    with pytest.raises(ExtensionRegistrationError, match="route"):
        api_no_route.register_companion_ws("pty", socket_path="daemon.sock")

    api = _make_plugin_api(tmp_path)
    for bad_name in ("", "/pty", "../pty", "pty?x=1", "pty#frag", "a\\b"):
        with pytest.raises(ExtensionRegistrationError):
            api.register_companion_ws(bad_name, socket_path="daemon.sock")

    for bad_sock in ("", ".", "../outside.sock", "/tmp/outside.sock", "a\\b.sock"):
        with pytest.raises(ExtensionRegistrationError):
            api.register_companion_ws("pty", socket_path=bad_sock)

    api.register_companion_ws("pty", socket_path="run/daemon.sock")
    abs_inside = str((tmp_path / "state" / "other.sock").resolve())
    api.register_companion_ws("term/events", socket_path=abs_inside)
    assert set(api._staged.ws_routes) == {
        "/api/extensions/ws-demo/ws/pty",
        "/api/extensions/ws-demo/ws/term/events",
    }
    assert api._staged.ws_routes["/api/extensions/ws-demo/ws/pty"]["socket_path"] == "run/daemon.sock"
    assert api._staged.ws_routes["/api/extensions/ws-demo/ws/term/events"]["socket_path"] == "other.sock"


def test_s2_out_of_process_catalog_validates_ws_routes(tmp_path):
    api = _make_plugin_api(tmp_path)
    skill = SimpleNamespace(name="ws-demo", skill_dir=tmp_path / "skill")
    skill.skill_dir.mkdir(exist_ok=True)

    _stage_out_of_process_surfaces(
        api,
        skill,
        {
            "ws_routes": [
                {
                    "path": "/api/extensions/ws-demo/ws/pty",
                    "socket_path": "daemon.sock",
                    "state_dir": "/ignored/untrusted/path",
                }
            ]
        },
    )
    staged = api._staged.ws_routes["/api/extensions/ws-demo/ws/pty"]
    assert staged["state_dir"] == str((tmp_path / "state").resolve())
    assert staged["socket_path"] == "daemon.sock"

    api_bad_ns = _make_plugin_api(tmp_path)
    with pytest.raises(ExtensionRegistrationError, match="escaped extension namespace"):
        _stage_out_of_process_surfaces(
            api_bad_ns,
            skill,
            {"ws_routes": [{"path": "/api/extensions/other/ws/pty", "socket_path": "daemon.sock"}]},
        )

    api_bad_sock = _make_plugin_api(tmp_path)
    with pytest.raises(ExtensionRegistrationError, match="invalid socket_path"):
        _stage_out_of_process_surfaces(
            api_bad_sock,
            skill,
            {"ws_routes": [{"path": "/api/extensions/ws-demo/ws/pty", "socket_path": "../escape.sock"}]},
        )


def _start_unix_ws_echo_server(sock_path: pathlib.Path):
    """Run a real Unix-domain WebSocket echo server in a background thread."""
    seen_paths: list[str] = []
    ready = threading.Event()
    stop_holder: dict[str, object] = {}

    async def _handler(conn):
        seen_paths.append(conn.request.path)
        async for message in conn:
            if isinstance(message, bytes):
                await conn.send(b"BIN:" + message)
            else:
                await conn.send(f"TXT:{message}")

    def _run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        stop_ev = asyncio.Event()
        stop_holder["loop"] = loop
        stop_holder["stop"] = stop_ev

        async def _serve():
            async with websockets.unix_serve(_handler, str(sock_path)) as server:
                ready.set()
                await stop_ev.wait()
                server.close()

        try:
            loop.run_until_complete(_serve())
        finally:
            loop.close()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    assert ready.wait(5), "unix websocket echo server failed to start"

    def _shutdown():
        loop = stop_holder.get("loop")
        stop_ev = stop_holder.get("stop")
        if isinstance(loop, asyncio.AbstractEventLoop) and isinstance(stop_ev, asyncio.Event):
            loop.call_soon_threadsafe(stop_ev.set)
        thread.join(timeout=5)

    return seen_paths, _shutdown


@pytest.mark.skipif(sys.platform == "win32", reason="Unix domain sockets unavailable on Windows")
def test_s2_companion_ws_bridges_binary_and_text_and_checks_origin(monkeypatch):
    from ouroboros import extension_registry_state
    monkeypatch.setenv("OUROBOROS_REVIEW_ENFORCEMENT", "blocking")
    # AF_UNIX sun_path is capped at 107 bytes on Linux; pytest's worktree tmp_path
    # exceeds that limit, so use a short temp directory prefix.
    tmp_kw = {"dir": "/tmp"} if pathlib.Path("/tmp").is_dir() else {}
    with tempfile.TemporaryDirectory(prefix="ow_", **tmp_kw) as short_dir:
        drive_root = pathlib.Path(short_dir)
        _install_extension(
            drive_root,
            "term-bridge",
            permissions=["route", "companion_process"],
            plugin_src=(
                "def register(api):\n"
                "    api.register_companion_ws('pty', socket_path='daemon.sock')\n"
            ),
        )
        state = extension_loader.reconcile_extension("term-bridge", drive_root, lambda: {}, repo_path="")
        assert state["live_loaded"] is True
        assert "/api/extensions/term-bridge/ws/pty" in extension_registry_state.list_ws_routes()
        assert "/api/extensions/term-bridge/ws/pty" in extension_loader.snapshot()["ws_routes"]

        spec = extension_registry_state.list_ws_routes()["/api/extensions/term-bridge/ws/pty"]
        sock_path = pathlib.Path(spec["state_dir"]) / spec["socket_path"]
        sock_path.parent.mkdir(parents=True, exist_ok=True)

        client = _make_client(drive_root, monkeypatch)

        # 1. Companion not running -> closes with 1013 (companion unavailable)
        with client.websocket_connect("/api/extensions/term-bridge/ws/pty") as ws:
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_text()
            assert exc_info.value.code == 1013

        # 2. Start real companion Unix-socket WS server
        seen_paths, shutdown = _start_unix_ws_echo_server(sock_path)
        try:
            # Cross-origin rejected before accept
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(
                    "/api/extensions/term-bridge/ws/pty",
                    headers={"Origin": "http://evil.example"},
                ):
                    pass

            # Origin: null rejected before accept
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(
                    "/api/extensions/term-bridge/ws/pty",
                    headers={"Origin": "null"},
                ):
                    pass

            # Same-origin succeeds and bridges BOTH binary and text frames + query string
            with client.websocket_connect(
                "/api/extensions/term-bridge/ws/pty?session_id=s1&project_id=p1",
                headers={"Origin": "http://testserver"},
            ) as ws:
                ws.send_bytes(b"\x00\x01\xffraw-pty")
                assert ws.receive_bytes() == b"BIN:\x00\x01\xffraw-pty"
                ws.send_text('{"type":"resize","cols":120,"rows":40}')
                assert ws.receive_text() == 'TXT:{"type":"resize","cols":120,"rows":40}'

            # Segment-prefix sub-path works too (/ws/pty/sess-42)
            with client.websocket_connect("/api/extensions/term-bridge/ws/pty/sess-42") as ws:
                ws.send_text("ping")
                assert ws.receive_text() == "TXT:ping"

            assert "/pty?session_id=s1&project_id=p1" in seen_paths
            assert "/pty/sess-42" in seen_paths

            # Unregistered route rejected before accept
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect("/api/extensions/term-bridge/ws/unknown"):
                    pass
        finally:
            shutdown()

        # Unload removes ws_routes cleanly
        extension_loader.unload_extension("term-bridge")
        assert "/api/extensions/term-bridge/ws/pty" not in extension_registry_state.list_ws_routes()


# ---------------------------------------------------------------------------
# Core /ws Origin == Host validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers, expected",
    [
        ({"host": "127.0.0.1:8765"}, True),  # non-browser client omitting Origin
        ({"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765"}, True),
        ({"host": "LOCALHOST:8765", "origin": "http://localhost:8765"}, True),
        ({"host": "example.com", "origin": "https://example.com"}, True),
        ({"host": "example.com:443", "origin": "https://example.com"}, True),
        ({"host": "[::1]:8765", "origin": "http://[::1]:8765"}, True),
        ({"host": "127.0.0.1:8765", "origin": "http://evil.example"}, False),
        ({"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:9999"}, False),
        ({"host": "127.0.0.1:8765", "origin": "null"}, False),
        ({"host": "127.0.0.1:8765", "origin": ""}, False),
        ({"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765@evil.example"}, False),
        ({"host": "127.0.0.1:8765", "origin": "file://127.0.0.1:8765"}, False),
        ({"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765/path"}, False),
        ({"host": "", "origin": "http://127.0.0.1:8765"}, False),
    ],
)
def test_validate_ws_origin_matrix(headers, expected):
    fake_ws = SimpleNamespace(headers=headers)
    assert validate_ws_origin(fake_ws) is expected


def test_core_ws_endpoint_rejects_cross_origin_before_accept(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)

    # Cross-origin rejected before accept
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws", headers={"Origin": "http://evil.example"}):
            pass

    # Origin: null rejected before accept
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws", headers={"Origin": "null"}):
            pass

    # Matching Origin accepted
    with client.websocket_connect("/ws", headers={"Origin": "http://testserver"}) as ws:
        ws.send_text("not-json")

    # Verify at raw ASGI level that cross-origin sends websocket.close WITHOUT websocket.accept
    # (ASGI 3.0 mandates HTTP 403 rejection when close precedes accept).
    sent: list[dict] = []

    async def _receive():
        return {"type": "websocket.connect"}

    async def _send(message):
        sent.append(message)

    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": "/ws",
        "raw_path": b"/ws",
        "query_string": b"",
        "headers": [
            (b"host", b"127.0.0.1:8765"),
            (b"origin", b"http://attacker.example"),
        ],
    }

    async def _run_raw():
        from starlette.websockets import WebSocket

        await ws_endpoint(WebSocket(scope, _receive, _send))

    asyncio.run(_run_raw())
    assert [m["type"] for m in sent] == ["websocket.close"]
    assert sent[0]["code"] == 1008
