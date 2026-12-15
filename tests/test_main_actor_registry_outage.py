"""Actual actor start and the sent request during a Project registry outage.

Disposable profiles only. The real ``OuroborosAgent.handle_task`` → ``_prepare_task_start`` →
``actor_settings_snapshot`` path runs; its body builds the real request with
``context.build_llm_messages`` and hands it to a fake model, which records what would be sent.
Only the host-attested Main lane (Web chat 1, the hidden/transport range below the Project floor,
or the positively bound external owner chat) may start without the registry; an explicit
Project, a moved task or an unknown address keeps failing with the outage.
"""
import os
import threading
import queue as queue_mod
from types import SimpleNamespace

import pytest

from ouroboros.projects_registry import RegistryUnavailableError
from tests import _memory_view_context as mvc

BOUND = 420514     # the owner's bound external transport chat (at/above the Project floor)
UNBOUND = 420515   # same numeric range, no binding: could be a Project room
# Open stream rows of the shared installation: never sent while placement is unconfirmed.
RAW_ROWS = ("hello back", "alpha question", "from the transport", "beta answer", "hidden note")


@pytest.fixture
def outage(tmp_path, monkeypatch):
    from supervisor import state

    env, memory, rooms = mvc.world(tmp_path)
    root = memory.drive_root
    monkeypatch.setattr(state, "load_state", lambda: {"owner_external_chat_id": BOUND})
    # The disposable actor has an available budget; never consult the installation's wallet.
    monkeypatch.setattr(state, "budget_remaining", lambda _state, *, strict: 10.0 if strict else 0)
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "state" / "projects.json").write_text("{incomplete", encoding="utf-8")
    sent = []

    class FakeModel:
        def chat(self, messages, **_kwargs):
            sent.append(messages)
            return {"role": "assistant", "content": "ok"}, {}

    def body(task):
        from ouroboros.context import build_llm_messages

        messages, _cap = build_llm_messages(env=env, memory=memory, task={"type": "task", "text": "hi", **task})
        FakeModel().chat(messages)
        return []

    from ouroboros.agent import OuroborosAgent
    from ouroboros.settings_integrity import task_settings_snapshot

    monkeypatch.setattr("ouroboros.subagent_runtime.apply_task_start_settings_or_disclose",
                        lambda *_a, **_k: task_settings_snapshot({}, os.environ))
    host = SimpleNamespace(env=SimpleNamespace(drive_root=root), _emit_live_log=lambda *_a, **_k: None,
                           _event_queue=None, _handle_task_scoped=body, _owner_message_admission_lock=threading.Lock(),
                           _busy=False, _accepting_owner_messages=False, _current_task_id=None, _current_chat_id=None,
                           _current_task_text="", _current_task_metadata={}, _last_activity_ts=None,
                           _incoming_messages=queue_mod.Queue())
    for name in ("handle_task", "_prepare_task_start", "_bind_turn", "_release_turn"):
        if hasattr(OuroborosAgent, name):
            setattr(host, name, getattr(OuroborosAgent, name).__get__(host))
    return SimpleNamespace(root=root, host=host, sent=sent, rooms=rooms)


def _text(messages):
    return "\n".join(block["text"] for block in messages[0]["content"])


@pytest.mark.parametrize("chat", [1, BOUND])
@pytest.mark.parametrize("direct", [True, False])
def test_proven_main_actor_starts_and_sends_sealed_main_story_without_raw_rows(outage, chat, direct):
    outage.host.handle_task({"id": f"main-{chat}", "type": "task", "chat_id": chat, "text": "hi",
                             "_is_direct_chat": direct})
    assert len(outage.sent) == 1  # the actor started and its request reached the (fake) model once
    text = _text(outage.sent[0])
    story = mvc.section(text, "## My story")
    # Main's whole story across rooms stays in view: the same as Web Main for the bound transport.
    assert "Main talk." in story and "Alpha began." in story and "Beta asked." in story
    assert "Room conversation is unavailable because Project placement cannot be confirmed" in text
    for raw in RAW_ROWS:
        assert raw not in text, raw


def test_bound_external_main_matches_web_main_view_and_unproven_chat_is_scoped(outage):
    from ouroboros import memory_view as mv

    root = outage.root
    web = mv.view_spec_for_task({"id": "w", "chat_id": 1}, root)
    bound = mv.view_spec_for_task({"id": "b", "chat_id": BOUND}, root)
    unproven = mv.view_spec_for_task({"id": "u", "chat_id": UNBOUND}, root)
    assert bound == web and web.story and web.room_id is None
    # Could be a Project room: no Main story or live rooms; its own marks only.
    assert (unproven.story, unproven.live_rooms, unproven.marks, unproven.room_id) == (
        False, "none", "room_and_global", None)


@pytest.mark.parametrize("task", [
    {"id": "unknown", "type": "task", "chat_id": UNBOUND, "text": "hi"},          # unproven address
    {"id": "explicit", "type": "task", "chat_id": 1, "project_id": "alpha", "text": "hi"},  # explicit Project
    {"id": "kid-2", "type": "task", "chat_id": 1, "parent_task_id": "bound", "root_task_id": "bound",
     "text": "hi"},                                                                # lineage moved to alpha
])
def test_unproven_or_project_actor_never_starts_as_main(outage, task):
    with pytest.raises(RegistryUnavailableError):
        outage.host.handle_task(task)
    assert outage.sent == []


def test_healthy_registry_keeps_project_binding_authoritative(tmp_path, monkeypatch):
    from supervisor import state
    from ouroboros.settings_integrity import _actor_project, _actor_scope

    _env, memory, _rooms = mvc.world(tmp_path)
    root = memory.drive_root
    monkeypatch.setattr(state, "load_state", lambda: {"owner_external_chat_id": BOUND})
    moved = _actor_project(_actor_scope({"id": "kid-3", "chat_id": 1, "parent_task_id": "bound",
                                         "root_task_id": "bound"}, root))
    assert moved and _actor_project(_actor_scope({"id": "m", "chat_id": BOUND}, root)) == ""
