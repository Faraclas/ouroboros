"""Continue retains canonical owner origin without changing Main-notice policy."""

import copy
import queue as stdqueue

import pytest

from tests._budget_pause_exact_helpers import _install_queue
from tests.test_owner_continue import NONCE, _interrupted, _owner_mail

pytestmark = pytest.mark.serial


@pytest.mark.parametrize("case", ["main-owner", "main-no-ref", "child", "project-no-ref"])
def test_continued_origin_reaches_main_notice_consumer_without_new_authority(tmp_path, monkeypatch, case):
    from ouroboros import usage_accounting as ua
    from ouroboros.dialogue_provenance import run_origin
    from ouroboros.loop_messages import _initialize_owner_directives
    from ouroboros.owner_continue import owner_sources
    from ouroboros.task_results import load_task_result
    from ouroboros.tools.control_runtime import _main_notice_refusal, _send_user_message
    from ouroboros.tools.tool_context import ToolContext
    from supervisor.continuation_admission import admit_continuation

    _queue, _state, workers = _install_queue(tmp_path, monkeypatch)
    project_id, chat_id = "", 1
    if case == "project-no-ref":
        from ouroboros.projects_registry import create_project

        project = create_project(tmp_path, "continued-project", name="Continued project")
        project_id, chat_id = project["id"], int(project["chat_id"])
    has_ref = case in {"main-owner", "child"}
    ref = {"chat_id": chat_id, "client_message_id": "owner-original"} if has_ref else {}
    _interrupted(tmp_path, chat_id=chat_id, project_id=project_id, origin_message_ref=ref)
    _owner_mail(tmp_path)
    before = load_task_result(tmp_path, "pred-1")
    sources = owner_sources(tmp_path, before, "pred-1")
    money = ua.read_usage_records(tmp_path)

    ack = admit_continuation("pred-1", action_nonce=NONCE)

    assert ack["ok"] and not ack["held"], ack
    successor = ack["successor_task_id"]
    row = next(task for task in workers.PENDING if task["id"] == successor)
    stored = load_task_result(tmp_path, successor)
    metadata = copy.deepcopy(stored["metadata"])
    assert metadata == row["metadata"]
    assert metadata["objective_author"] == {"kind": "continuation", "predecessor_task_id": "pred-1"}
    # Held quote handles and open relay return addresses survive Continue (K3/K4).
    assert metadata["continuation"]["owner_sources"] == {
        "original": sources["original"], "schedule": None, "later": sources["later"],
        "held_owner_messages": sources["held_owner_messages"], "open_relays": sources["open_relays"]}
    assert metadata["continuation"]["peer_context"] == sources["peer_context"]
    for key, value in before["billing_group"].items():
        assert metadata["continuation"][key] == value
    assert row["deadline_at"] == before["deadline_at"]
    assert ua.read_usage_records(tmp_path) == money

    if case == "child":
        metadata.update(parent_task_id=successor, delegation_role="subagent")
    events = stdqueue.Queue()
    ctx = ToolContext(repo_dir=tmp_path, drive_root=tmp_path, current_chat_id=chat_id,
                      task_id="child-of-continue" if case == "child" else successor,
                      task_metadata=metadata, event_queue=events)
    allowed = case in {"main-owner", "project-no-ref"}
    refusal = _main_notice_refusal(ctx, chat_id)
    assert bool(refusal) is not allowed, refusal
    result = _send_user_message(ctx, "A continued-task notice.", destination="main")
    if allowed:
        assert result == "OK: notice sent to the main chat."
        notice = events.get_nowait()
        assert notice["chat_id"] == 1 and notice["system_type"] == "main_notice"
    else:
        assert result.startswith("⚠️ MAIN_NOTICE_BLOCKED:")
        assert events.empty() and not ctx.pending_events
    assert _send_user_message(ctx, "An ordinary update.", destination="current").startswith("OK:")
    current = events.get_nowait()
    assert current["chat_id"] == chat_id and current["system_type"] == "proactive_message"
    if case == "main-owner":
        assert metadata["origin_message_ref"] == ref
        assert metadata["origin_message_text"] == sources["original"]["content"]
        assert run_origin({"metadata": metadata})["owner_ingress"]
    elif not has_ref:
        assert not metadata.get("origin_message_ref") and not metadata.get("origin_suppressed")
        assert not run_origin({"metadata": metadata})["owner_ingress"]
    _initialize_owner_directives(ctx, [{"role": "user", "content": row["text"]}])
    assert [item["content"] for item in ctx._owner_directives] == [
        "Write the Friday report", "Also add the charts", "Use last week's numbers"]
    assert all(item["content"] != row["text"] for item in ctx._owner_directives)


@pytest.mark.parametrize("case", ["main", "project-folderless", "project-foldered"])
def test_continue_direct_turn_preserves_resource_intent_for_followup(tmp_path, monkeypatch, case):
    """Continuing an interrupted direct turn (_is_direct_chat=True, no resource_intent)
    stamps the pooled successor's resource_intent (and resolves room_default workspace_root
    in a foldered Project room) so follow-ups scheduled from the successor resolve cleanly."""
    from ouroboros.projects_registry import bind_task_to_project, create_project
    from ouroboros.task_results import load_task_result
    from ouroboros.tools.followup import followup_resource_intent
    from ouroboros.tools.tool_context import ToolContext
    from supervisor.continuation_admission import admit_continuation
    from supervisor.schedule_occurrence import resolve_resource

    drive = tmp_path / "drive"
    drive.mkdir()
    _queue, _state, workers = _install_queue(drive, monkeypatch)
    project_id, chat_id, folder = "", 1, None
    if case != "main":
        if case == "project-foldered":
            folder = tmp_path / "room-repo"
            folder.mkdir()
        project = create_project(
            drive, "direct-project", name="Direct project",
            working_dir=str(folder) if folder else "",
        )
        project_id, chat_id = project["id"], int(project["chat_id"])
    _interrupted(
        drive, chat_id=chat_id, project_id=project_id, _is_direct_chat=True,
        origin_message_ref={"chat_id": chat_id, "client_message_id": "owner-direct"},
    )
    if project_id:
        bind_task_to_project(drive, "pred-1", project_id, chat_id, origin={"absent": "mid_task_no_origin"})

    ack = admit_continuation("pred-1", action_nonce=NONCE)
    assert ack["ok"] and not ack["held"], ack
    successor = ack["successor_task_id"]
    row = next(task for task in workers.PENDING if task["id"] == successor)
    stored = load_task_result(drive, successor)
    expected_intent = (
        {"kind": "system_repo"} if case == "main"
        else {"kind": "room_default", "project_id": project_id}
    )
    assert row["metadata"]["resource_intent"] == expected_intent
    assert stored["metadata"]["resource_intent"] == expected_intent
    if case == "project-foldered":
        assert row["workspace_root"] == str(folder.resolve())
        assert row["workspace_mode"] == "external"
        assert stored["workspace_root"] == str(folder.resolve())
    else:
        assert not row.get("workspace_root")

    ctx = ToolContext(
        repo_dir=tmp_path, drive_root=drive, current_chat_id=chat_id,
        project_id=project_id, task_id=successor, task_metadata=copy.deepcopy(row["metadata"]),
        is_direct_chat=False,
        workspace_root=folder.resolve() if folder else None,
    )
    intent = followup_resource_intent(ctx, ctx.task_metadata, project_id)
    assert intent == expected_intent
    scheduled_task = {"id": "followup-1", "text": "Verify adoption", "metadata": {}, **({"project_id": project_id} if project_id else {})}
    hold, _basis = resolve_resource(scheduled_task, {
        "id": "sched-1",
        "followup_origin": {"task_id": successor, "root_task_id": successor},
        "task": {"metadata": {"origin_task_id": successor, "resource_intent": intent}},
    })
    assert hold is None
    assert scheduled_task["metadata"]["resource_intent"] == expected_intent
    if case == "project-foldered":
        assert scheduled_task["workspace_root"] == str(folder.resolve())
    else:
        assert not scheduled_task.get("workspace_root")


def test_continue_direct_turn_in_unusable_project_folder_refuses_loudly(tmp_path, monkeypatch):
    from ouroboros.projects_registry import bind_task_to_project, create_project, update_project
    from supervisor.continuation_admission import admit_continuation

    drive = tmp_path / "drive"
    drive.mkdir()
    _queue, _state, workers = _install_queue(drive, monkeypatch)
    missing = tmp_path / "deleted-folder"
    missing.mkdir()
    replacement = tmp_path / "reattached-folder"
    replacement.mkdir()
    project = create_project(drive, "broken-project", name="Broken", working_dir=str(missing))
    pid, cid = project["id"], int(project["chat_id"])
    missing.rmdir()
    _interrupted(
        drive, chat_id=cid, project_id=pid, _is_direct_chat=True,
        origin_message_ref={"chat_id": cid, "client_message_id": "owner-direct"},
    )
    bind_task_to_project(drive, "pred-1", pid, cid, origin={"absent": "mid_task_no_origin"})
    ack = admit_continuation("pred-1", action_nonce=NONCE)
    assert ack["ok"] is False and ack["error"] == "workspace_unusable", ack
    assert not workers.PENDING
    # Re-attaching the room to a different folder must succeed on the same-nonce retry.
    update_project(drive, pid, working_dir=str(replacement))
    retry = admit_continuation("pred-1", action_nonce=NONCE)
    assert retry["ok"] is True and not retry["held"], retry
    row = next(task for task in workers.PENDING if task["id"] == retry["successor_task_id"])
    assert row["workspace_root"] == str(replacement.resolve())
