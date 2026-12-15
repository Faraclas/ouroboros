"""Book projections share captured sources without narrowing Main Max."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from ouroboros import context
from ouroboros.context_fit import MinimumViewUnfit, build_context_fit_plan
from ouroboros.memory import Memory
from tests._dialogue import import_all


def _capture(tmp_path, task=None, *, system_prompt="I am Ouroboros."):
    repo, drive = tmp_path / "repo", tmp_path / "data"
    files = {
        "prompts/SYSTEM.md": system_prompt, "BIBLE.md": "The complete constitution.",
        "docs/ARCHITECTURE.md": "# Body\n\nThe whole body map.\n\n## Chapters\n\n- [Runtime](architecture/runtime.md)\n",
        "docs/architecture/runtime.md": "# Runtime\n\nHow I keep work alive.\n\n## Execution\n\nFull mechanism and WHY.\n",
        "docs/DEVELOPMENT.md": "# Engineering\n\nHow I change.\n\n## Chapters\n\n- [Change](development/change.md)\n",
        "docs/development/change.md": "# Change\n\nHow changes remain coherent.\n\n## Practice\n\nFull engineering discipline.\n",
    }
    for path, text in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    memory = Memory(drive_root=drive, repo_dir=repo)
    memory.ensure_files()
    (drive / "memory" / "identity.md").write_text("My complete identity.")
    (drive / "memory" / "dialogue_summary.md").write_text("My whole earlier biography.")
    (drive / "memory" / "scratchpad.md").write_text("Parent's unselected current working note.")
    (drive / "logs").mkdir(exist_ok=True)
    (drive / "logs" / "chat.jsonl").write_text(json.dumps({"direction": "in", "chat_id": 1,
                                                          "text": "Unselected raw parent conversation."}) + "\n")
    # Book captures here exercise healthy, already prepared dialogue, not cutover
    # timing. No registry is seeded: first use still needs real absence proof.
    import_all(drive)
    env = SimpleNamespace(repo_dir=repo, drive_root=drive, repo_path=lambda p: repo / p,
                          drive_path=lambda p: drive / p)
    task = {"id": "book-test", "type": "task", "text": "Read my body", **(task or {})}
    return env, context._capture_context_core(env, memory, task, None, None), task


def _plan(env, core, task, mode, window=0):
    def route(*a, **kw):
        return ({"model": "fixture", "provider": "fixture"}, SimpleNamespace(
            route_fp="fixture", status="asserted" if window else "unprobeable", stale=False, window_tokens=window))
    return build_context_fit_plan(env, core, task, preferred_mode=mode, route_resolver=route)


def _text(plan, mode):
    return "\n".join(p["text"] for p in plan.projection(mode).system_message()["content"])


def test_main_max_and_nano_use_the_same_captured_book_bytes(tmp_path):
    env, core, task = _capture(tmp_path)
    plan = _plan(env, core, task, "nano")
    assert plan.initial_mode == "nano"
    full, nano = _text(plan, "max"), _text(plan, "nano")
    for mode in ("max", "low", "nano"):
        text = _text(plan, mode)
        assert "My complete identity." in text
        assert "My whole earlier biography." in text
        assert "The complete constitution." in text
        assert text.count("How I keep work alive.") == 1
    for text in (full, _text(plan, "low"), nano):
        assert "Full mechanism and WHY." not in text and "Full engineering discipline." not in text
        assert "docs/architecture/runtime.md" in text and "docs/development/change.md" in text
    assert "Parent's unselected current working note." in full
    assert "Unselected raw parent conversation." in full
    assert "Full mechanism and WHY." not in nano and "Full engineering discipline." not in nano
    assert "docs/architecture/runtime.md" in nano and "docs/development/change.md" in nano
    assert str(env.repo_dir) not in plan.projection("max").system_message()["content"][0]["text"]
    # Reading a newer file cannot mutate an already captured source or cached prefix.
    before = json.dumps(plan.messages_for("max"), sort_keys=True)
    (env.repo_dir / "docs/architecture/runtime.md").write_text("changed source")
    assert json.dumps(plan.messages_for("max"), sort_keys=True) == before
    assert _text(plan, "nano") == nano


def test_registry_loss_withholds_room_rows_without_breaking_context(tmp_path):
    from ouroboros import chat_chain, dialogue_store, memory_reader, project_registry_recovery, projects_registry
    from ouroboros.chronicle_store import ChronicleStore
    from ouroboros.memory_view import snapshot_from_json, working_sources_line
    from ouroboros.tools.chronicle import _read_node, host_stamp, page_covers

    drive = tmp_path / "data"
    (drive / "memory").mkdir(parents=True, exist_ok=True)
    (drive / "memory" / "dialogue_summary.md").write_text("My whole earlier biography.", encoding="utf-8")
    project = projects_registry.create_project(drive, "before-loss", name="Before loss")
    project_chat = project["chat_id"]
    dialogue_store.append(drive, "chat", {
        "direction": "in", "chat_id": 1, "source": "web", "text": "Sealed Main dialogue.",
    })
    dialogue_store.append(drive, "chat", {
        "direction": "in", "chat_id": project_chat, "source": "web", "text": "Sealed Project dialogue.",
    })
    dialogue_store.append(drive, "chat", {
        "direction": "in", "chat_id": project_chat, "source": "web", "text": "Only in the Project.",
    })
    addresses = {row.get("text"): addr for addr, row, _pos in chat_chain.iter_rows(drive)}
    author = {"kind": "mind", "focus": {"role": "integrator"}, "task_id": "seed-task"}
    store = ChronicleStore(drive)
    assert store.ensure_activated()["kind"] == "activation"
    main_read = page_covers(drive, "1", from_addr=addresses["Sealed Main dialogue."],
                            to_addr=addresses["Sealed Main dialogue."])
    proj_read = page_covers(drive, str(project_chat), from_addr=addresses["Sealed Project dialogue."],
                            to_addr=addresses["Sealed Project dialogue."])
    main_page = store.publish_page(
        room_id="1", text="Authoritative Main sealed page.", covers=main_read["covers"], author=author,
        host_stamp=host_stamp(drive, main_read["covers"]["task_ids"], rows=main_read["rows"]),
    )
    proj_page = store.publish_page(
        room_id=str(project_chat), text="Authoritative Project sealed page.", covers=proj_read["covers"],
        author=author, host_stamp=host_stamp(drive, proj_read["covers"]["task_ids"], rows=proj_read["rows"]),
    )
    assert main_page.ok and proj_page.ok, (main_page, proj_page)
    main_page_id, proj_page_id = main_page.record["id"], proj_page.record["id"]
    main_part = store.publish_part(
        room_id="1", text="Authoritative Main sealed part.", member_ids=[main_page_id],
        author=author, expected_sequence=store.room_head("1"),
    )
    assert main_part.ok, main_part
    main_part_id = main_part.record["id"]
    global_mark = store.mark(
        {"kind": "record", "id": main_part_id}, "Authoritative global mark.",
        author, room_id="1", scope="global",
    )
    proj_mark = store.mark(
        {"kind": "record", "id": proj_page_id}, "Project room mark.",
        author, room_id=str(project_chat), scope="room",
    )
    assert global_mark.ok and proj_mark.ok, (global_mark, proj_mark)

    project_registry_recovery.primary_path(drive).write_text("{")
    project_registry_recovery.committed_path(drive).write_bytes(b"")

    env, core, task = _capture(tmp_path, {"type": "chat", "chat_id": 1})
    snapshot = snapshot_from_json(core.memory_view_json)
    assert snapshot.active and snapshot.store_status["state"] == "active"
    assert snapshot.registry_unavailable
    assert snapshot.store_status["room_placement"] == "project_registry_unavailable"
    assert snapshot.spec.room_id is None and snapshot.room is None and not snapshot.live_rooms

    neutral_label = f"Unknown room [chat_id={project_chat}]"
    plan = _plan(env, core, task, "max")
    assert "Parent's unselected current working note." in _text(plan, "max")
    for mode in ("max", "low", "nano"):
        rendered = _text(plan, mode)
        assert "The complete constitution." in rendered and "My complete identity." in rendered
        assert "docs/architecture/runtime.md" in rendered
        assert "## My story" in rendered and "## My story — unavailable now" not in rendered
        assert "My whole earlier biography." in rendered
        assert "Authoritative Main sealed part." in rendered
        assert "Authoritative Project sealed page." in rendered
        assert "## Marks I keep in view" in rendered
        assert "Authoritative global mark." in rendered
        assert "Project room mark." in rendered
        assert neutral_label in rendered
        assert "Project Before loss" not in rendered
        assert "Project placement cannot be confirmed" in rendered
        assert "Only in the Project." not in rendered
        assert "Unselected raw parent conversation." not in rendered
        assert "## This room (" not in rendered and "## Live rooms" not in rendered
        assert "## Other rooms (on demand)" not in rendered

    # Immediate coupling: story reader, chronicle node reader (page + part) and working sources stay honest.
    story_read = memory_reader.read_memory(drive, "catalog", {"area": "story"})
    assert story_read["state"] == "active"
    by_id = {entry["id"]: entry for entry in story_read["entries"]}
    assert by_id[main_part_id]["label"] == "Main"
    assert by_id[proj_page_id]["label"] == neutral_label
    assert "Authoritative Main sealed page." in _read_node(drive, main_page_id, 0, 4000)
    assert "Authoritative Main sealed part." in _read_node(drive, main_part_id, 0, 4000)
    sources_text = working_sources_line(snapshot.spec, snapshot)
    assert "the top level of your story" in sources_text and "all memory marks" in sources_text
    assert "one line per other live room" not in sources_text and "other rooms' pages" in sources_text

    # Known non-Main Project integrator stays scoped (no Main story or unproved room marks/dialogue).
    _env_p, core_p, task_p = _capture(tmp_path, {"type": "chat", "chat_id": project_chat, "project_id": project["id"]})
    snap_p = snapshot_from_json(core_p.memory_view_json)
    assert snap_p.active and snap_p.registry_unavailable and snap_p.spec.room_id is None
    assert not snap_p.spec.story and snap_p.spec.marks == "room_and_global"
    rendered_p = _text(_plan(_env_p, core_p, task_p, "max"), "max")
    assert "Authoritative global mark." in rendered_p
    assert "Project placement cannot be confirmed" in rendered_p
    assert "Authoritative Main sealed part." not in rendered_p
    assert "Project room mark." not in rendered_p
    assert "Only in the Project." not in rendered_p
    assert project_registry_recovery.primary_path(drive).read_text() == "{"


def test_child_keeps_identity_and_book_orientation_but_not_biography_by_default(tmp_path):
    env, core, task = _capture(tmp_path, {"delegation_role": "subagent"})
    text = _text(_plan(env, core, task, "max"), "max")
    assert "My whole earlier biography." not in text and "My complete identity." in text
    assert "How I keep work alive." in text and "How changes remain coherent." in text
    assert "Full mechanism and WHY." not in text
    assert "Parent's unselected current working note." not in text
    assert "Unselected raw parent conversation." not in text
    # The child role line is carried verbatim: it no longer names tools or claims the
    # parent's selected discussion is attached (that claim was false: nothing attached it).
    assert "Work from this assignment first" in text and "name what you read in your report" in text
    assert "The shared biography is loaded above" not in text
    assert "parent's selected discussion" not in text


def test_child_can_explicitly_select_biography_without_parent_scratchpad(tmp_path):
    env, core, task = _capture(tmp_path, {"delegation_role": "subagent", "memory_view": {"story": True}})
    text = _text(_plan(env, core, task, "max"), "max")
    assert "My whole earlier biography." in text and "My complete identity." in text
    assert "Parent's unselected current working note." not in text


@pytest.mark.parametrize("mode", ["max", "low", "nano"])
@pytest.mark.parametrize("task_fields", [
    {},
    {"metadata": {"source": "task_followup", "origin_task_id": "earlier-owner"}},
    {"delegation_role": "subagent"},
], ids=["root", "scheduled-related-root", "native-child"])
def test_current_shared_prompt_reaches_each_native_context(tmp_path, mode, task_fields):
    """Delivery of the complete source, not a keyword/obedience assertion."""
    prompt = (Path(__file__).resolve().parents[1] / "prompts" / "SYSTEM.md").read_text(encoding="utf-8")
    env, core, task = _capture(tmp_path, task_fields, system_prompt=prompt)
    rendered = _text(_plan(env, core, task, mode), mode)
    assert rendered.count(prompt) == 1


def test_missing_chapter_cannot_masquerade_as_a_complete_book(tmp_path):
    env, _core, task = _capture(tmp_path)
    (env.repo_dir / "docs/architecture/runtime.md").unlink()
    memory = Memory(drive_root=env.drive_root, repo_dir=env.repo_dir)
    core = context._capture_context_core(env, memory, task, None, None)
    plan = _plan(env, core, task, "max")
    for mode in ("max", "low", "nano"):
        assert "Reference book source unavailable" in _text(plan, mode)
    assert not any(book.book_id == "architecture" for book in core.reference_books)


def test_large_nano_task_retains_exact_owner_source_without_changing_max(tmp_path):
    from ouroboros.artifacts import read_actor_source_bytes

    task_text = "The exact whole task with a late correction. " * 10000 + "FINAL OWNER CRITERION"
    env, core, task = _capture(tmp_path, {"text": task_text})
    # An unknown window does not hide the owner's words to chase the Nano target (#1527, owner A).
    unknown = _plan(env, core, task, "nano")
    assert unknown.messages_for("nano")[-1]["content"] == task_text
    assert unknown.nano_projection.user_content_json is None
    # A known window that cannot hold them: the exact source replaces them, and the pointer request fits.
    window = 81920
    plan = _plan(env, core, task, "nano", window)
    nano = plan.messages_for("nano")[-1]["content"]
    assert nano.startswith("[Exact task input source]")
    ref = json.loads(nano[nano.index("{"):])
    original = json.loads(read_actor_source_bytes(env.drive_root, task["id"], ref))
    assert original == task_text
    assert plan.messages_for("max")[-1]["content"] == task_text
    assert "FINAL OWNER CRITERION" in json.loads(core.user_content_json)
    assert plan.nano_projection.estimated_tokens < window
    # Only a window that cannot hold even the pointer request names the incompatibility.
    with pytest.raises(MinimumViewUnfit, match="cannot fit"):
        _plan(env, core, task, "nano", 10_000)


def test_authored_common_understanding_is_resident_with_every_note_summary(tmp_path):
    """The authored summary is the resident face of a note, common orientation or not."""
    from ouroboros.knowledge import resolve_knowledge_address, write_knowledge_note

    env, _core, task = _capture(tmp_path)
    write_knowledge_note(resolve_knowledge_address(env.drive_root, "overview"),
                        "Our shared understanding includes context-sensitive preferences.")
    write_knowledge_note(resolve_knowledge_address(env.drive_root, "people/alex"),
                        "---\ntype: relationship\ntitle: Alex\nsummary: Details belong to their source.\n---\nDetailed source.")
    sections = "\n".join(context.build_knowledge_sections(env))
    assert "context-sensitive preferences" in sections
    assert "people/alex" in sections and "Alex" in sections
    assert "Details belong to their source" in sections
    assert "Detailed source." not in sections  # the body still belongs to its own note
    assert "scope='global'" in sections
