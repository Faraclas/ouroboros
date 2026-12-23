"""Phase 1 Route to Discord: settings/registry, APIs, runtime facts, alerts outbox, and close cleanup."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from ouroboros import config, context_runtime_facts, discord_routing, projects_registry as registry
from ouroboros.gateway.host_service import create_host_service_app
from ouroboros.gateway.router import collect_routes
from ouroboros.owner_quiz import record_asked
from ouroboros.skill_loader import skill_state_dir
from ouroboros.task_results import STATUS_COMPLETED, STATUS_FAILED, write_task_result
from ouroboros.tools.presence import _configure_presence
from supervisor.events_chat_delivery import _handle_send_quiz
from supervisor.queue_transitions import reconcile_terminal_task_projections
from tests.test_host_service_api import FakeBridge, _seed_token


@pytest.fixture
def env(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    settings_path = data_dir / "settings.json"
    monkeypatch.setattr(config, "DATA_DIR", data_dir, raising=True)
    monkeypatch.setattr(config, "SETTINGS_PATH", settings_path, raising=True)
    monkeypatch.delenv("OUROBOROS_ROUTE_TO_DISCORD", raising=False)
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    config.reset_runtime_mode_baseline_for_tests()
    alpha = registry.create_project(data_dir, "alpha", name="Alpha")
    beta = registry.create_project(data_dir, "beta", name="Beta")
    closed = registry.create_project(data_dir, "closed-room", name="Closed Room")
    registry.begin_project_deletion(data_dir, "closed-room")
    registry.complete_project_deletion(data_dir, "closed-room")
    yield SimpleNamespace(root=data_dir, alpha=alpha, beta=beta, closed=closed)
    config.reset_runtime_mode_baseline_for_tests()


def _make_gateway_client(root):
    app = Starlette(routes=collect_routes(data_dir=root))
    app.state.drive_root = root
    app.state.repo_dir = root
    return TestClient(app)


def test_defaults_main_cascade_and_independent_project_overrides(env):
    assert config.SETTINGS_DEFAULTS["OUROBOROS_ROUTE_TO_DISCORD"] == "false"
    assert config.get_route_to_discord() is False
    assert registry.get_project(env.root, "alpha")["route_to_discord"] is False
    assert registry.get_project(env.root, "beta")["route_to_discord"] is False

    with _make_gateway_client(env.root) as client:
        # Toggling Main ON updates global setting and ALL active projects (not tombstoned ones)
        res = client.post("/api/owner/route-to-discord", json={"enabled": True})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True and body["enabled"] is True and body["project_id"] == ""
        assert set(body["updated_projects"]) == {"alpha", "beta"}
        assert config.get_route_to_discord() is True
        assert registry.get_project(env.root, "alpha")["route_to_discord"] is True
        assert registry.get_project(env.root, "beta")["route_to_discord"] is True
        assert registry.get_reserved_project(env.root, "closed-room")["route_to_discord"] is False

        # Individual project override via /api/owner/route-to-discord
        res = client.post("/api/owner/route-to-discord", json={"enabled": False, "project_id": "alpha"})
        assert res.status_code == 200, res.text
        assert res.json()["project"]["route_to_discord"] is False
        assert config.get_route_to_discord() is True
        assert registry.get_project(env.root, "alpha")["route_to_discord"] is False
        assert registry.get_project(env.root, "beta")["route_to_discord"] is True

        # Individual project override via /api/projects/{id}/update
        upd = client.post("/api/projects/alpha/update", json={"route_to_discord": True})
        assert upd.status_code == 200, upd.text
        assert upd.json()["project"]["route_to_discord"] is True
        bad = client.post("/api/projects/alpha/update", json={"route_to_discord": "yes"})
        assert bad.status_code == 400
        missing = client.post("/api/owner/route-to-discord", json={"enabled": True, "project_id": "does-not-exist"})
        assert missing.status_code == 404

        # Toggling Main OFF resets all active projects back to False
        res = client.post("/api/owner/route-to-discord", json={"enabled": False})
        assert res.status_code == 200, res.text
        assert config.get_route_to_discord() is False
        assert registry.get_project(env.root, "alpha")["route_to_discord"] is False
        assert registry.get_project(env.root, "beta")["route_to_discord"] is False

        # /api/state exposes top-level route_to_discord and per-project route_to_discord
        client.post("/api/owner/route-to-discord", json={"enabled": True, "project_id": "beta"})
        state_resp = client.get("/api/state")
        assert state_resp.status_code == 200, state_resp.text
        state = state_resp.json()
        assert state["route_to_discord"] is False
        by_id = {p["id"]: p for p in state["projects"]}
        assert by_id["alpha"]["route_to_discord"] is False
        assert by_id["beta"]["route_to_discord"] is True


def test_context_runtime_facts_and_configure_presence_action(env):
    # Defaults
    main_fact = context_runtime_facts.discord_routing_fact({"id": "t-main"})
    assert main_fact["scope"] == "main" and main_fact["route_to_discord"] is False
    room_fact = context_runtime_facts._project_room_fact({"id": "t-proj", "project_id": "alpha"})
    assert room_fact["route_to_discord"] is False
    proj_fact_off = context_runtime_facts.discord_routing_fact({"id": "t-proj", "project_id": "alpha"})
    assert proj_fact_off["route_to_discord"] is False
    assert "project_send" in proj_fact_off["rule"]

    # Tool configure_presence(action='set_route_to_discord') requires owner provenance
    non_owner_ctx = SimpleNamespace(
        drive_root=env.root, budget_drive_root=env.root, is_direct_chat=True, task_metadata={"wake_cause": "focus"}
    )
    blocked_out = _configure_presence(non_owner_ctx, "set_route_to_discord", enabled=True)
    assert "Only your human switches Route to Discord" in blocked_out

    ctx = SimpleNamespace(
        drive_root=env.root, budget_drive_root=env.root, is_direct_chat=True, task_metadata={"origin_message_ref": {"chat_id": 1}}
    )
    out_main = json.loads(_configure_presence(ctx, "set_route_to_discord", enabled=True))
    assert out_main["ok"] is True and out_main["enabled"] is True
    assert set(out_main["updated_projects"]) == {"alpha", "beta"}
    assert context_runtime_facts.discord_routing_fact({"id": "t-main"})["route_to_discord"] is True
    assert context_runtime_facts._project_room_fact({"id": "t-proj", "project_id": "alpha"})["route_to_discord"] is True

    out_proj = json.loads(_configure_presence(ctx, "set_route_to_discord", enabled=False, project_id="alpha"))
    assert out_proj["ok"] is True and out_proj["project_id"] == "alpha" and out_proj["enabled"] is False
    assert context_runtime_facts._project_room_fact({"id": "t-proj", "project_id": "alpha"})["route_to_discord"] is False
    assert context_runtime_facts.discord_routing_fact({"id": "t-proj", "project_id": "beta"})["route_to_discord"] is True


def test_discord_alerts_outbox_gating_dedupe_and_host_service_api(env):
    _seed_token(
        env.root,
        skill="discord-presence",
        token="disc-tok",
        permissions=["inject_chat", "presence"],
        manifest_permissions=["inject_chat", "presence"],
    )
    bridge = FakeBridge()
    app = create_host_service_app(env.root, bridge_getter=lambda: bridge)
    headers = {"x-skill-token": "disc-tok"}

    # Host Service project lookup exposes route_to_discord
    with TestClient(app) as client:
        assert client.get("/identity", headers=headers).json()["discord_alerts_version"] == 1
        assert client.get("/chat/projects/alpha", headers=headers).json()["project"]["route_to_discord"] is False
        assert client.get("/chat/discord-alerts", headers=headers).json() == {"ok": True, "alerts": [], "after": 0}

    # With route_to_discord=False, neither blocking escalate nor root task completion/failure enqueues anything
    class _QuizBridge:
        def send_quiz(self, *_a, **_k):
            return True, ""

    evt_ctx = SimpleNamespace(DRIVE_ROOT=env.root, bridge=_QuizBridge(), append_jsonl=lambda *_a, **_k: None)
    write_task_result(env.root, "root-off", STATUS_COMPLETED, result="Done silently", chat_id=env.alpha["chat_id"], project_id="alpha")
    record_asked(env.root, "root-off", quiz_id="q-off", question="Need choice?", options=["A"], wait_for_answer=True, chat_id=env.alpha["chat_id"])
    _handle_send_quiz(
        {"task_id": "root-off", "quiz_id": "q-off", "chat_id": env.alpha["chat_id"],
         "question": "Need choice?", "options": [{"label": "A"}], "wait_for_answer": True},
        evt_ctx,
    )
    reconcile_terminal_task_projections(env.root, "root-off")
    assert not discord_routing.alerts_db_path(env.root).exists()

    # Turn route_to_discord ON for alpha only
    discord_routing.set_route_to_discord(env.root, True, project_id="alpha", broadcast=False)
    with TestClient(app) as client:
        assert client.get("/chat/projects/alpha", headers=headers).json()["project"]["route_to_discord"] is True

    # Non-blocking quiz (wait_for_answer=False) must NOT enqueue
    write_task_result(env.root, "root-on", STATUS_COMPLETED, result="All set", chat_id=env.alpha["chat_id"], project_id="alpha")
    record_asked(env.root, "root-on", quiz_id="q-nonblock", question="FYI?", options=["OK"], wait_for_answer=False, chat_id=env.alpha["chat_id"])
    _handle_send_quiz(
        {"task_id": "root-on", "quiz_id": "q-nonblock", "chat_id": env.alpha["chat_id"],
         "question": "FYI?", "options": [{"label": "OK"}], "wait_for_answer": False},
        evt_ctx,
    )
    assert discord_routing.list_discord_alerts(env.root)["alerts"] == []

    # Blocking quiz (wait_for_answer=True) enqueues once (idempotent on duplicate call)
    record_asked(env.root, "root-on", quiz_id="q-block", question="Deploy now?", options=["Yes", "No"], wait_for_answer=True, chat_id=env.alpha["chat_id"])
    _handle_send_quiz(
        {"task_id": "root-on", "quiz_id": "q-block", "chat_id": env.alpha["chat_id"],
         "question": "Deploy now?", "options": [{"label": "Yes"}, {"label": "No"}], "wait_for_answer": True},
        evt_ctx,
    )
    discord_routing.maybe_enqueue_blocking_quiz_alert(
        env.root, chat_id=env.alpha["chat_id"], task_id="root-on", quiz_id="q-block",
        question="Deploy now?", options=[{"label": "Yes"}], wait_for_answer=True,
    )

    # Root completion and root failure enqueue; subagent child does NOT enqueue
    reconcile_terminal_task_projections(env.root, "root-on")
    write_task_result(env.root, "root-fail", STATUS_FAILED, error="Build broke", chat_id=env.alpha["chat_id"], project_id="alpha")
    reconcile_terminal_task_projections(env.root, "root-fail")
    write_task_result(
        env.root, "child-1", STATUS_COMPLETED, result="Subagent finished",
        chat_id=env.alpha["chat_id"], project_id="alpha",
        parent_task_id="root-on", root_task_id="root-on", delegation_role="subagent",
    )
    reconcile_terminal_task_projections(env.root, "child-1")

    with TestClient(app) as client:
        page = client.get("/chat/discord-alerts", headers=headers)
        assert page.status_code == 200, page.text
        alerts = page.json()["alerts"]
        assert [a["kind"] for a in alerts] == ["blocking_question", "task_completed", "task_failed"]
        assert all(a["project_id"] == "alpha" for a in alerts)
        assert alerts[0]["quiz_id"] == "q-block"
        assert "Deploy now?" in alerts[0]["summary"]

        # Ack first two alerts; only task_failed remains unacked
        ack = client.post("/chat/discord-alerts", headers=headers, json={"ack": [alerts[0]["alert_id"], alerts[1]["alert_id"]]})
        assert ack.status_code == 200 and len(ack.json()["acked"]) == 2
        remaining = client.get("/chat/discord-alerts", headers=headers).json()["alerts"]
        assert [a["kind"] for a in remaining] == ["task_failed"]
        # Unauthenticated request is rejected
        assert client.get("/chat/discord-alerts").status_code == 403


def test_disabled_skill_project_close_thread_cleanup(env):
    # Seed discord-presence transport.sqlite while skill is NOT enabled
    state_dir = skill_state_dir(env.root, "discord-presence")
    db_path = state_dir / "transport.sqlite"
    inc = env.alpha["routing_incarnation"]
    with sqlite3.connect(str(db_path)) as db:
        db.execute(
            "CREATE TABLE project_threads (project TEXT, incarnation TEXT, body TEXT NOT NULL, PRIMARY KEY(project, incarnation))"
        )
        db.execute(
            "INSERT INTO project_threads VALUES (?, ?, ?)",
            ("alpha", inc, json.dumps({
                "project_id": "alpha", "incarnation": inc, "account": "111", "parent": "222",
                "name": "Alpha", "thread_id": "999000111", "state": "bound", "error": "",
            })),
        )
        db.commit()

    # Missing token marks cleanup_pending without crashing
    no_tok = discord_routing.cleanup_project_discord_threads(env.root, "alpha", token="")
    assert no_tok["status"] == "missing_token"
    with sqlite3.connect(str(db_path)) as db:
        row = json.loads(db.execute("SELECT body FROM project_threads WHERE project='alpha'").fetchone()[0])
    assert row["state"] == "cleanup_pending"

    # Metadata mismatch withholds DELETE
    calls = []

    def bad_parent_rest(path, method="GET"):
        calls.append((method, path))
        return {"id": "999000111", "type": 11, "parent_id": "wrong-parent"}

    bad_out = discord_routing.cleanup_project_discord_threads(env.root, "alpha", rest_call=bad_parent_rest)
    assert bad_out["status"] == "partial" and calls == [("GET", "/channels/999000111")]

    # Valid GET + DELETE deletes thread and marks state='deleted'
    calls.clear()

    def good_rest(path, method="GET"):
        calls.append((method, path))
        if method == "GET":
            return {"id": "999000111", "type": 11, "parent_id": "222"}
        return {}

    out = discord_routing.cleanup_project_discord_threads(env.root, "alpha", rest_call=good_rest)
    assert out == {"status": "ok", "cleaned": ["999000111"], "errors": []}
    assert calls == [("GET", "/channels/999000111"), ("DELETE", "/channels/999000111")]
    with sqlite3.connect(str(db_path)) as db:
        row = json.loads(db.execute("SELECT body FROM project_threads WHERE project='alpha'").fetchone()[0])
    assert row["state"] == "deleted" and row["error"] == ""

    # Already deleted row is a clean no-op
    calls.clear()
    again = discord_routing.cleanup_project_discord_threads(env.root, "alpha", rest_call=good_rest)
    assert again["status"] == "no_threads" and calls == []


def test_complete_project_deletion_triggers_nonblocking_cleanup(env, monkeypatch):
    triggered = []
    monkeypatch.setattr(
        discord_routing,
        "trigger_project_discord_thread_cleanup_async",
        lambda root, pid, **kw: triggered.append((str(root), pid)) or True,
    )
    registry.begin_project_deletion(env.root, "alpha")
    completed = registry.complete_project_deletion(env.root, "alpha")
    assert completed["lifecycle"] == registry.PROJECT_TOMBSTONED
    assert triggered == [(str(env.root), "alpha")]
