"""Projects gateway handlers (multi-project, v6.32.0).

Thin transport over ``ouroboros.projects_registry`` — list/create plus the
per-project chat id the UI needs to open a project thread. No business logic
here (Gateway Boundary rule).
"""

from __future__ import annotations

import logging
from typing import Any

from starlette.requests import Request
from ouroboros.gateway._helpers import UTF8JSONResponse as JSONResponse

from ouroboros.gateway._helpers import json_exception, request_drive_root, request_repo_dir
from ouroboros.project_admission import ProjectAdmissionError

log = logging.getLogger(__name__)

# Project name auto-derived from the task objective is capped here so the
# sidebar label stays readable; the live card keeps showing full progress.
_MAX_DERIVED_NAME = 60

def _task_from_live_queue(drive_root: object, task_id: str) -> dict:
    """The task dict of a still-RUNNING/PENDING task from the queue snapshot.

    A main-chat task's task_result carries its fields only once it is written (a
    plain chat task writes them at finish). But the owner converts a card while
    the task is IN-PROGRESS, so load_task_result can miss it and the name falls
    back to the bare id (observed live: task-ae349c73). The queue snapshot
    persists every PENDING/RUNNING task (title/objective/description) at
    assignment, so it is the reliable in-flight source. Never raises."""
    try:
        import json
        import pathlib

        snap = pathlib.Path(str(drive_root)) / "state" / "queue_snapshot.json"
        if not snap.exists():
            return {}
        data = json.loads(snap.read_text(encoding="utf-8"))
        for bucket in ("running", "pending"):
            for row in (data.get(bucket) or []):
                if not isinstance(row, dict):
                    continue
                task = row.get("task") if isinstance(row.get("task"), dict) else {}
                if str(task.get("id") or row.get("id") or "") == str(task_id):
                    return task
    except Exception:
        log.debug("_task_from_live_queue failed", exc_info=True)
    return {}


def _owner_request_text(drive_root: object, task_id: str, hint: str = "") -> str:
    """The owner's ORIGINAL request for a task, UNtruncated (unlike the 60-char
    project name). Preference: persisted/live ``objective`` (what the owner asked)
    then ``description`` then ``title``; finally the frontend ``objective_hint``
    (the owner's last main-chat request, for an in-progress DIRECT conversion with
    no server-side record yet). Used to identify the canonical owner row projected
    into the Project lens; the row itself is never copied. Never raises."""
    try:
        from ouroboros.task_results import load_task_result

        result = load_task_result(drive_root, task_id) or {}
    except Exception:
        log.debug("_owner_request_text: load_task_result failed", exc_info=True)
        result = {}
    live = _task_from_live_queue(drive_root, task_id)
    for field in ("objective", "description", "title"):
        for src in (result, live):
            value = str((src or {}).get(field) or "").strip()
            if value:
                return value
    return " ".join(str(hint or "").split())


def _owner_task_origin(drive_root: object, task_id: str) -> dict:
    """The typed binding origin for a post-hoc conversion of ``task_id``.

    Reads the ingress-captured ``origin_message_ref``/``origin_message_text``
    from the persisted task result or the live queue record (identity by value —
    never re-derived from content). A pre-v6.73.0 task without a captured origin
    converts with the typed ``post_hoc_unresolved`` reason: its start message is
    honestly not projectable, never silently empty."""
    sources = []
    try:
        # Freshest first: the authoritative IN-MEMORY queue (the gateway runs in
        # the supervisor's process), so a conversion clicked right after enqueue
        # — before any snapshot/task_result persistence — still finds the origin.
        import supervisor.queue as queue_mod
        from supervisor.queue import _queue_lock

        tid = str(task_id or "")
        with _queue_lock:
            for pending in queue_mod.PENDING:
                if isinstance(pending, dict) and str(pending.get("id") or "") == tid:
                    sources.append(dict(pending))
            running_meta = queue_mod.RUNNING.get(tid)
            if isinstance(running_meta, dict) and isinstance(running_meta.get("task"), dict):
                sources.append(dict(running_meta["task"]))
    except Exception:
        log.debug("_owner_task_origin in-memory queue lookup failed", exc_info=True)
    try:
        # Child-merging reader (scope r3 advisory): a forked/workspace ROOT's
        # running record lives on its CHILD drive; the effective-status SSOT
        # merges it so a post-hoc conversion of a terminal forked root still
        # finds the captured origin.
        from ouroboros.task_status import load_effective_task_result

        sources.append(load_effective_task_result(drive_root, task_id) or {})
        sources.append(_task_from_live_queue(drive_root, task_id) or {})
    except Exception:
        log.debug("_owner_task_origin lookup failed", exc_info=True)
    for source in sources:
        ref = source.get("origin_message_ref")
        if isinstance(ref, dict) and ref:
            text = source.get("origin_message_text")
            if not (isinstance(text, str) and text.strip()):
                # A malformed record (ref without its cross-thread text copy)
                # degrades to the typed absence — never an unhandled 500.
                continue
            return {"ref": dict(ref), "text": text}
    return {"absent": "post_hoc_unresolved"}


def _derive_project_name(drive_root: object, task_id: str) -> str:
    """Best-effort, NO-extra-request project name for a "turn into project" card.

    Names the project with zero human input and zero extra LLM call (owner P1).
    Preference order: the model-coined short ``title`` (set at card creation),
    then the task ``objective`` (the owner's original request), then
    ``description`` — each looked up first in the persisted task_result and then
    in the live queue snapshot (for an in-progress conversion). Finally an empty
    string so the caller supplies a generic id fallback. Never raises."""
    try:
        from ouroboros.task_results import load_task_result

        result = load_task_result(drive_root, task_id) or {}
    except Exception:
        log.debug("_derive_project_name: load_task_result failed", exc_info=True)
        result = {}
    live = _task_from_live_queue(drive_root, task_id)
    raw = ""
    for field in ("title", "objective", "description"):
        for src in (result, live):
            value = str((src or {}).get(field) or "").strip()
            if value:
                raw = value
                break
        if raw:
            break
    cleaned = " ".join(raw.split())
    if len(cleaned) > _MAX_DERIVED_NAME:
        cleaned = cleaned[: _MAX_DERIVED_NAME - 1].rstrip() + "…"
    return cleaned


def _preset_suggested_name(drive_root: object, task_id: str) -> str:
    """The name already sitting in this task's ``suggested_name`` slot, read from
    the persisted result then the live queue. Reused by turn-into-project so the
    conversion needs no extra LLM call.

    Two producers fill that slot and this function cannot tell them apart, which
    is why its naming reason says only where the name was READ: the proactive
    card namer coins one with a model for a Main-chat turn, and headless
    admission derives one lexically from the request's first line. Empty when
    neither has run (a convert click within the first ~second). Never raises."""
    try:
        from ouroboros.task_results import load_task_result

        result = load_task_result(drive_root, task_id) or {}
    except Exception:
        log.debug("_preset_suggested_name: load_task_result failed", exc_info=True)
        result = {}
    live = _task_from_live_queue(drive_root, task_id)
    for src in (result, live):
        value = str((src or {}).get("suggested_name") or "").strip()
        if value:
            return value
    return ""


def _explicit_task_title(drive_root: object, task_id: str) -> str:
    """Existing model-authored task title, before any naming fallback/call."""
    try:
        from ouroboros.task_results import load_task_result

        result = load_task_result(drive_root, task_id) or {}
    except Exception:
        log.debug("_explicit_task_title: load_task_result failed", exc_info=True)
        result = {}
    for source in (result, _task_from_live_queue(drive_root, task_id)):
        value = str((source or {}).get("title") or "").strip()
        if value:
            return _cap_name(value)
    return ""


# Human labels for the skill-lifecycle job kinds that ``skill_lifecycle_queue.
# _chat_task_id`` encodes into a synthetic task id (skill_lifecycle_<kind>_<target>_<job>).
_SKILL_LIFECYCLE_KINDS = {
    "install": "Install skill",
    "review": "Review skill",
    "enable": "Enable skill",
    "disable": "Disable skill",
    "remove": "Remove skill",
    "update": "Update skill",
    "deps": "Skill dependencies",
    "dependency": "Skill dependencies",
    "dependencies": "Skill dependencies",
}


def _skill_name_from_task(drive_root: object, task_id: str) -> str:
    """An explicit skill name carried by a skill/system task (``skill`` /
    ``metadata.skill`` / ``target``), persisted-result first then live queue.
    Empty if none. Never raises."""
    try:
        from ouroboros.task_results import load_task_result

        result = load_task_result(drive_root, task_id) or {}
    except Exception:
        result = {}
    live = _task_from_live_queue(drive_root, task_id)
    for src in (result, live):
        if not isinstance(src, dict):
            continue
        meta = src.get("metadata") if isinstance(src.get("metadata"), dict) else {}
        for value in (src.get("skill"), meta.get("skill"), src.get("target")):
            name = str(value or "").strip()
            if name:
                return name
    return ""


def _cap_name(name: str) -> str:
    name = " ".join(str(name or "").split())
    if len(name) > _MAX_DERIVED_NAME:
        return name[: _MAX_DERIVED_NAME - 1].rstrip() + "…"
    return name


def _system_task_display_name(drive_root: object, task_id: str) -> str:
    """A human project name for a NON-human (skill/system) task that carries no
    owner request text — so "turn into project" never dead-ends at the neutral
    "New project". Source order: an explicit ``skill`` field, then the structural
    ``skill_lifecycle_<kind>_<target>_<job>`` task-id form coined by
    ``skill_lifecycle_queue._chat_task_id``. NOT a semantic gate (P5): it reads an
    explicit field and a known structural id shape, never the objective text.
    Empty when the task is not a recognized system task. Never raises."""
    tid = str(task_id or "")
    explicit_skill = _skill_name_from_task(drive_root, tid)
    if tid.startswith("skill_lifecycle_"):
        parts = tid[len("skill_lifecycle_"):].split("_")
        kind = parts[0] if parts else ""
        kind_label = _SKILL_LIFECYCLE_KINDS.get(kind, ("Skill " + kind).strip() or "Skill task")
        # target = explicit skill field, else the id segments between kind and the
        # trailing sanitized job-id segment. Best-effort; the name is cosmetic.
        target = explicit_skill
        if not target and len(parts) >= 3:
            target = "_".join(parts[1:-1]).strip("_")
        elif not target and len(parts) == 2:
            target = parts[1].strip("_")
        target = " ".join(str(target or "").split())
        return _cap_name(f"{kind_label}: {target}" if target else kind_label)
    if explicit_skill:
        return _cap_name(f"Skill: {explicit_skill}")
    return ""


def _emit_naming_reason(drive_root: object, task_id: str, name: str, reason: str) -> None:
    """Durable structured telemetry for HOW a project was named (which fallback path
    fired) so a future "New project" regression is visible in events.jsonl instead of
    silent (north star: transparency). Written only where a project is really CREATED.
    Best-effort; never raises."""
    try:
        import pathlib

        from ouroboros.utils import append_jsonl, utc_now_iso

        append_jsonl(pathlib.Path(str(drive_root)) / "logs" / "events.jsonl", {
            "ts": utc_now_iso(), "type": "project_named",
            "task_id": str(task_id), "name": str(name), "reason": str(reason),
        })
    except Exception:
        log.debug("_emit_naming_reason failed", exc_info=True)


async def api_projects_list(request: Request) -> JSONResponse:
    try:
        from ouroboros.projects_registry import (
            projects_summary,
        )

        drive_root = request_drive_root(request)
        if "chat_id" in request.query_params:
            return JSONResponse({"projects": [_public_project_row(r) for r in projects_summary(drive_root, chat_id=request.query_params["chat_id"])]})
        return JSONResponse({"projects": [_public_project_row(r) for r in projects_summary(drive_root, limit=200)]})
    except Exception as exc:
        return json_exception(exc)


async def api_projects_catalog(request: Request) -> JSONResponse:
    from ouroboros.project_management import ProjectManagementError, project_catalog
    from ouroboros.gateway._helpers import run_sync_to_completion

    try:
        try:
            offset = int(request.query_params.get("offset", "0"))
            limit = int(request.query_params.get("limit", "50"))
        except ValueError:
            raise ProjectManagementError("invalid_catalog", "offset and limit must be integers")
        page = await run_sync_to_completion(
            project_catalog, request_drive_root(request),
            lifecycle=request.query_params.get("lifecycle", "all"), q=request.query_params.get("q", ""),
            offset=offset, limit=limit, parent_id=request.query_params.get("parent_id"))
        return JSONResponse(page)
    except ProjectManagementError as exc:
        return JSONResponse({"error": str(exc), "reason_code": exc.reason}, status_code=exc.status_code)
    except Exception as exc:
        return json_exception(exc)


async def api_project_detail(request: Request) -> JSONResponse:
    from ouroboros.project_management import ProjectManagementError, project_detail_view
    from ouroboros.gateway._helpers import run_sync_to_completion

    try:
        view = await run_sync_to_completion(
            project_detail_view, request_drive_root(request), str(request.path_params["project_id"]),
            resource_preview=request.query_params.get("resource_preview") == "1",
            inspect_resource=request.query_params.get("inspect_resource", ""),
            system_repo_dir=getattr(request.app.state, "repo_dir", None))
        return JSONResponse(view)
    except ProjectManagementError as exc:
        return JSONResponse({"error": str(exc), "reason_code": exc.reason}, status_code=exc.status_code)
    except Exception as exc:
        return json_exception(exc)


async def _project_management_write(request: Request, action: str, body: dict | None = None) -> JSONResponse:
    from ouroboros import project_management as management
    from ouroboros.gateway._helpers import run_sync_to_completion

    try:
        root, pid = request_drive_root(request), str(request.path_params["project_id"])
        if action == "add":
            row = await run_sync_to_completion(management.add_project_resource, root, pid,
                                               body["path"], body.get("label", ""))
        elif action == "detach":
            row = await run_sync_to_completion(management.detach_project_resource, root, pid,
                                               str(request.path_params["resource_id"]))
        else:
            row = await run_sync_to_completion(management.reopen_project, root, pid)
        _broadcast_projects_changed(row["id"], row["chat_id"])
        return JSONResponse({"project": await run_sync_to_completion(management.project_detail, root, row["id"])})
    except management.ProjectManagementError as exc:
        return JSONResponse({"error": str(exc), "reason_code": exc.reason}, status_code=exc.status_code)
    except Exception as exc:
        return json_exception(exc)


async def api_project_reopen(request: Request) -> JSONResponse:
    return await _project_management_write(request, "reopen")


async def api_project_resource_add(request: Request) -> JSONResponse:
    from ouroboros.gateway.client_contracts import ProjectResourceRequest
    from ouroboros.gateway.schema import validate_ingress

    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "body must be a JSON object", "reason_code": "invalid_resource"}, status_code=400)
    errors = validate_ingress(body, ProjectResourceRequest)
    if errors:
        return JSONResponse({"error": errors[0], "reason_code": "invalid_resource"}, status_code=400)
    return await _project_management_write(request, "add", body)


async def api_project_resource_detach(request: Request) -> JSONResponse:
    return await _project_management_write(request, "detach")


def _public_project_row(row: dict) -> dict:
    """Strip internal transient fields outside the declared ProjectEntry ABI."""
    return {k: v for k, v in row.items() if k != "pending_source"} if isinstance(row, dict) and "pending_source" in row else row


async def api_projects_create(request: Request) -> JSONResponse:
    """POST /api/projects — create a project from one of FOUR sources (v6.59.0):

    - ``path=``       attach an existing owner folder (validated on the RESOLVED
                      realpath; optional ``init_git`` makes an attach-snapshot
                      commit — NEVER auto-init without the flag);
    - ``git_url=``    server-side clone into the durable projects root (atomic
                      tmp→rename, non-interactive, typed ``auth_required``);
    - ``with_workspace`` provision a fresh genesis folder (pre-v6.59 behavior);
    - none of these   a file-less project (research/chat-only).

    ``provenance`` (attached|cloned|genesis|none) + ``clone_url`` are recorded as
    historical facts; ``trusted_at`` is stamped automatically for attach/clone
    (the notification trust model — attaching IS the owner's explicit grant).
    """
    try:
        import asyncio

        from ouroboros.project_facts import explicit_project_id_ok, project_id_from_display_name, sanitize_project_id
        from ouroboros.projects_registry import (
            PROJECT_NAME_MAX, create_project, ensure_project_workspace, project_admission_basis, update_project)
        from ouroboros.utils import utc_now_iso

        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
        # Executable gateway ABI (ABI-3, Q7=A): type-check the declared
        # ProjectCreateRequest fields (all optional) before bespoke parsing.
        from ouroboros.gateway.contracts import ProjectCreateRequest
        from ouroboros.gateway.schema import validate_ingress

        schema_errors = validate_ingress(body, ProjectCreateRequest)
        if schema_errors:
            return JSONResponse(
                {"error": f"invalid request body: {schema_errors[0]}",
                 "schema_errors": schema_errors[:8]},
                status_code=400,
            )
        if "external_conversation_name" in body:
            from ouroboros.project_management import validate_conversation_name
            validate_conversation_name(body["external_conversation_name"])
        name = str(body.get("name") or "").strip()
        if len(name) > PROJECT_NAME_MAX:
            return JSONResponse(
                {"error": f"name must be <= {PROJECT_NAME_MAX} characters"},
                status_code=400,
            )
        raw_id = str(body.get("id") or body.get("project_id") or "").strip()
        if raw_id and not explicit_project_id_ok(raw_id):
            return JSONResponse(
                {"error": f"id {raw_id!r} is not filesystem-clean (lowercase alphanumeric/_/-/., <=64 chars)"},
                status_code=400,
            )
        if not raw_id:
            # Name-only creation (the New Project dialog): derive a clean id; a
            # non-ASCII display name falls back to a deterministic hash id.
            raw_id = project_id_from_display_name(name)
        if not raw_id:
            return JSONResponse({"error": "id or name is required"}, status_code=400)
        attach_path = str(body.get("path") or "").strip()
        git_url = str(body.get("git_url") or "").strip()
        with_workspace = bool(body.get("with_workspace"))
        if sum(1 for flag in (bool(attach_path), bool(git_url), with_workspace) if flag) > 1:
            return JSONResponse({"error": "choose ONE source: path= (attach) | git_url= (clone) | with_workspace (genesis)"}, status_code=400)
        drive_root = request_drive_root(request)
        repo_dir = request_repo_dir(request)

        # An EXISTING id + a requested source is a conflict, checked BEFORE any
        # clone/validation side effect (adversarial r1): silently re-sourcing an
        # existing row would leave the registry lying (clone_url=B, working_dir=A)
        # and the fresh clone dangling. Source-less create stays idempotent.
        from ouroboros.projects_registry import get_project
        from ouroboros import project_registry_recovery
        from ouroboros.project_sources import build_pending_create_source, matches_pending_create_source

        pid = sanitize_project_id(raw_id)

        def _lookup_for_create():
            project_registry_recovery.settle_recoverable_staged(drive_root)
            return get_project(drive_root, pid, strict=True)

        _existing = await asyncio.to_thread(_lookup_for_create)
        resuming_sourced = matches_pending_create_source(
            _existing, attach_path=attach_path, git_url=git_url, with_workspace=with_workspace,
            init_git=bool(body.get("init_git")), system_repo_dir=repo_dir, drive_root=drive_root)
        resume_basis = project_admission_basis(_existing["id"], _existing) if resuming_sourced else None
        saved_pending_src = dict(_existing.get("pending_source") or {}) if resuming_sourced else None
        if _existing and (attach_path or git_url or with_workspace) and not resuming_sourced:
            return JSONResponse({"error": f"project {pid!r} already exists — pick another name/id (re-sourcing an existing project is not supported)",
                                 "error_code": "project_exists"}, status_code=409)
        if not _existing:
            from ouroboros.project_management import check_new_project_parent
            await asyncio.to_thread(check_new_project_parent, drive_root, pid, body.get("parent_id", ""))
        working_dir, provenance, clone_url = "", "none", ""
        init_git_skipped: list = []
        init_git_warnings: list = []
        init_git_record = None
        if attach_path:
            from ouroboros.project_sources import attach_snapshot_init, validate_attach_path
            from ouroboros.workspace_admission import WorkspaceRootError, validate_workspace_root

            resolved, error = validate_attach_path(attach_path, system_repo_dir=repo_dir, drive_root=drive_root)
            if error:
                return JSONResponse({"error": error}, status_code=400)
            if bool(body.get("init_git")):
                if not (resolved / '.git').exists():
                    from ouroboros.project_footprint import first_observation
                    init_git_record = await asyncio.to_thread(first_observation, str(resolved / '.git'), source='git_initialized', origin='project_created')
                elif resuming_sourced and isinstance(saved_pending_src, dict):
                    init_git_record = saved_pending_src.get("init_git_record")
                # The explicit choice may create a standalone repository inside
                # an existing one. Validate that resulting worktree geometry.
                init_error, init_git_skipped = await asyncio.to_thread(attach_snapshot_init, resolved, warnings=init_git_warnings)
                if init_error:
                    return JSONResponse({"error": f"init_git failed: {init_error}"}, status_code=400)
            try:
                resolved = await asyncio.to_thread(validate_workspace_root, resolved, system_repo_dir=repo_dir, drive_root=drive_root)
            except WorkspaceRootError as exc:
                return JSONResponse({"error": str(exc), **({'created_git_path': init_git_record['path']} if init_git_record else {})}, status_code=400)
            working_dir, provenance = str(resolved), "attached"
        elif git_url:
            import pathlib
            existing_dir = str((_existing or {}).get("working_dir") or "").strip()
            if resuming_sourced and existing_dir and pathlib.Path(existing_dir).is_dir():
                working_dir, provenance, clone_url = existing_dir, "cloned", git_url
            else:
                from ouroboros.project_sources import clone_project_repo

                cloned, code, detail = await asyncio.to_thread(clone_project_repo, git_url, raw_id)
                if code:
                    status = 401 if code == "auth_required" else 400
                    return JSONResponse({"error": detail, "error_code": code}, status_code=status)
                working_dir, provenance, clone_url = cloned, "cloned", git_url

        sourced_request = bool(attach_path or git_url or with_workspace)
        pending_src = build_pending_create_source(
            attach_path=attach_path, git_url=git_url, with_workspace=with_workspace,
            resolved_path=working_dir if attach_path else "", working_dir=working_dir,
            init_git=bool(body.get("init_git")), init_git_record=init_git_record)
        entry = dict(_existing) if resuming_sourced else create_project(
            drive_root, pid, name=name, working_dir=working_dir, origin="owner_ui",
            parent_id=body.get("parent_id", ""), external_conversation_name=body.get("external_conversation_name"),
            pending_source=pending_src)
        if not resuming_sourced and sourced_request and entry.get("created") is False:
            if not matches_pending_create_source(
                entry, attach_path=attach_path, git_url=git_url, with_workspace=with_workspace,
                init_git=bool(body.get("init_git")), system_repo_dir=repo_dir, drive_root=drive_root):
                return JSONResponse({"error": f"project {pid!r} already exists — pick another name/id (re-sourcing an existing project is not supported)",
                                     "error_code": "project_exists"}, status_code=409)
        expected_basis = resume_basis if resuming_sourced else (project_admission_basis(entry["id"], entry) if sourced_request else None)
        expected_pending_src = saved_pending_src if resuming_sourced else ((dict(entry.get("pending_source") or {}) or None) if sourced_request else None)
        expected_wdir = (working_dir if resuming_sourced else str(entry.get("working_dir") or "")) if sourced_request else None
        if git_url and working_dir:
            from ouroboros.project_footprint import record_clone_creation
            await asyncio.to_thread(record_clone_creation, drive_root, entry['id'], working_dir,
                                    expected_working_dir=expected_wdir, expected_pending_source=expected_pending_src)
        if init_git_record:
            from ouroboros.project_footprint import store_observation
            await asyncio.to_thread(store_observation, drive_root, entry['id'], init_git_record,
                                    expected_working_dir=expected_wdir, expected_pending_source=expected_pending_src)
        if with_workspace:
            provisioned = await asyncio.to_thread(
                ensure_project_workspace, drive_root, entry["id"], repo_dir, return_project=True,
                admission_basis=expected_basis, expected_pending_source=expected_pending_src, finalize_genesis=True)
            if not provisioned or not str(provisioned.get("working_dir") or "").strip():
                return JSONResponse({"error": "Project room was saved, but its Git workspace could not be provisioned; retry the same create request to finish provisioning.",
                                     "error_code": "workspace_provisioning_incomplete", "project_id": entry["id"], "retryable": True}, status_code=503)
            entry = provisioned
            workspace = str(entry.get("working_dir") or "").strip()
            if workspace:
                working_dir, provenance = workspace, "genesis"
        if working_dir and not str(entry.get("working_dir") or "").strip():
            entry = update_project(drive_root, entry["id"], working_dir=working_dir,
                                   admission_basis=expected_basis, expected_pending_source=expected_pending_src) or entry
        if not sourced_request and (_existing or entry.get("created") is False):
            return JSONResponse({"project": _public_project_row(entry)})
        stamped = entry if (with_workspace and entry.get("provenance") == "genesis") else update_project(
            drive_root, entry["id"], admission_basis=expected_basis, expected_pending_source=expected_pending_src,
            provenance=provenance, clone_url=clone_url,
            trusted_at=utc_now_iso() if provenance in ("attached", "cloned") else str(entry.get("trusted_at") or ""))
        payload: dict = {"project": _public_project_row(stamped or entry)}
        if init_git_warnings:
            from ouroboros.utils import append_jsonl
            payload["init_git_warnings"] = init_git_warnings
            try:
                append_jsonl(drive_root / "logs" / "events.jsonl", {
                    "ts": utc_now_iso(), "type": "project_capture_advisory", "project_id": entry["id"],
                    "findings": init_git_warnings,
                })
            except Exception:
                log.warning("Project capture advisory could not be logged", exc_info=True)
        if init_git_skipped:
            # Disclosed omission (P1): credential-shaped files excluded from the
            # attach snapshot; they stay untracked via .git/info/exclude.
            payload["init_git_skipped"] = init_git_skipped[:50]
        # Other open tabs learn of the new project immediately, matching the
        # update/delete/promote siblings (scope r6: creation relied on the 20s poll).
        _broadcast_projects_changed(str(entry.get("id") or ""), entry.get("chat_id"))
        return JSONResponse(payload)
    except Exception as exc:
        from ouroboros.project_management import ProjectManagementError

        if isinstance(exc, ProjectManagementError):
            return JSONResponse({"error": str(exc), "reason_code": exc.reason}, status_code=exc.status_code)
        if isinstance(exc, ProjectAdmissionError):
            return JSONResponse({"error": str(exc), "reason_code": exc.reason}, status_code=409)
        return json_exception(exc)


async def api_project_update(request: Request) -> JSONResponse:
    """Name/pin, parent-only, or an exact-baseline authored-content save."""
    try:
        from ouroboros.projects_registry import PROJECT_NAME_MAX, get_project, update_project

        project_id = str(request.path_params.get("project_id") or "").strip()
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "body must be valid JSON text"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
        drive_root = request_drive_root(request)
        if {"external_conversation_name", "expected_conversation_name"} & body.keys():
            from ouroboros.project_management import ProjectManagementError, update_conversation_name
            from ouroboros.gateway._helpers import run_sync_to_completion
            if set(body) != {"external_conversation_name", "expected_conversation_name"}:
                return JSONResponse({"error": "Save conversation name separately with its expected saved value"}, status_code=400)
            try:
                entry = await run_sync_to_completion(update_conversation_name, drive_root, project_id,
                    name=body["external_conversation_name"], expected=body["expected_conversation_name"])
            except ProjectManagementError as exc:
                return JSONResponse({"error": str(exc), "reason_code": exc.reason}, status_code=exc.status_code)
            _broadcast_projects_changed(entry["id"], entry["chat_id"])
            return JSONResponse({"project": entry})
        if "parent_id" in body:
            from ouroboros import project_management as management
            from ouroboros.gateway._helpers import run_sync_to_completion

            if any(key in body for key in ("name", "pinned", "route_to_discord", "description", "notes", "expected_content", "working_dir", "expected_location")):
                return JSONResponse(
                    {"error": "Save parent_id separately from other Project fields",
                     "reason_code": "invalid_project_parent"}, status_code=400)
            try:
                entry = await run_sync_to_completion(management.reparent_project,
                    drive_root, str(request.path_params.get("project_id") or ""), body["parent_id"])
            except management.ProjectManagementError as exc:
                return JSONResponse({"error": str(exc), "reason_code": exc.reason}, status_code=exc.status_code)
            _broadcast_projects_changed(entry["id"], entry["chat_id"])
            return JSONResponse({"project": entry})
        if "working_dir" in body or "expected_location" in body:
            from ouroboros import project_management as management
            from ouroboros.gateway._helpers import run_sync_to_completion
            if set(body) != {"working_dir", "expected_location"}:
                return JSONResponse({"error": "Save working_dir and expected_location separately",
                                     "reason_code": "invalid_project_location"}, status_code=400)
            try:
                entry = await run_sync_to_completion(management.update_project_location,
                    drive_root, project_id, working_dir=body["working_dir"],
                    expected_location=body["expected_location"], system_repo_dir=request_repo_dir(request))
            except management.ProjectLocationConflict as exc:
                return JSONResponse({"error": str(exc), "reason_code": exc.reason,
                                     "current_location": exc.current_location}, status_code=409)
            except management.ProjectManagementError as exc:
                return JSONResponse({"error": str(exc), "reason_code": exc.reason}, status_code=exc.status_code)
            _broadcast_projects_changed(entry["id"], entry["chat_id"])
            return JSONResponse({"project": entry})
        if any(key in body for key in ("description", "notes", "expected_content")):
            from ouroboros import project_management as management
            from ouroboros.gateway._helpers import run_sync_to_completion
            from ouroboros.gateway.client_contracts import ProjectUpdateRequest
            from ouroboros.gateway.schema import validate_ingress

            if "name" in body or "pinned" in body or "route_to_discord" in body:
                return JSONResponse(
                    {"error": "Save description/notes separately from name or pinned",
                     "reason_code": "invalid_project_content"}, status_code=400)
            errors = validate_ingress(body, ProjectUpdateRequest)
            if errors:
                return JSONResponse(
                    {"error": errors[0], "reason_code": "invalid_project_content"}, status_code=400)
            updates = {key: body[key] for key in ("description", "notes") if key in body}
            try:
                entry = await run_sync_to_completion(
                    management.update_project_content, drive_root, project_id,
                    expected_content=body.get("expected_content"), **updates)
            except management.ProjectContentConflict as exc:
                return JSONResponse(
                    {"error": str(exc), "reason_code": exc.reason,
                     "current_content": exc.current_content}, status_code=exc.status_code)
            except management.ProjectManagementError as exc:
                return JSONResponse(
                    {"error": str(exc), "reason_code": exc.reason}, status_code=exc.status_code)
            _broadcast_projects_changed(entry["id"], entry["chat_id"])
            return JSONResponse({"project": entry})
        if get_project(drive_root, project_id, strict=True) is None:
            return JSONResponse({"error": f"unknown project: {project_id}"}, status_code=404)
        updates = {}
        if "name" in body:
            name = str(body.get("name") or "").strip()
            if not name or len(name) > PROJECT_NAME_MAX:
                return JSONResponse({"error": f"name must be 1 to {PROJECT_NAME_MAX} characters"}, status_code=400)
            updates["name"] = name
        if "pinned" in body:
            if type(body["pinned"]) is not bool:
                return JSONResponse({"error": "pinned must be a boolean"}, status_code=400)
            updates["pinned"] = body["pinned"]
        if "route_to_discord" in body:
            if type(body["route_to_discord"]) is not bool:
                return JSONResponse({"error": "route_to_discord must be a boolean"}, status_code=400)
            updates["route_to_discord"] = body["route_to_discord"]
        if not updates:
            return JSONResponse({"error": "name, pinned, or route_to_discord is required"}, status_code=400)
        entry = update_project(drive_root, project_id, **updates)
        if entry is None:
            return JSONResponse({"error": "project is no longer active"}, status_code=409)
        _broadcast_projects_changed(str((entry or {}).get("id") or project_id), (entry or {}).get("chat_id"))
        return JSONResponse({"project": _public_project_row(entry)})
    except Exception as exc:
        return json_exception(exc)


async def api_project_delete(request: Request) -> JSONResponse:
    """Fence admission, cancel the live tree, then preserve a tombstone.

    The response acknowledges that deletion has STARTED; cancellation runs off
    the event loop because cancelling a running task may join/respawn a worker.
    Chat, history, memory, id and bindings stay. Optional cleanup is a separate
    durable request executed by that worker only AFTER the tombstone fence.
    """
    try:
        from ouroboros.projects_registry import (
            PROJECT_TOMBSTONED,
            begin_project_deletion,
            get_reserved_project,
        )
        from supervisor.task_lifecycle import start_project_deletion
        from ouroboros.gateway._helpers import run_sync_to_completion

        project_id = str(request.path_params.get("project_id") or "").strip()
        drive_root = request_drive_root(request)
        entry = await run_sync_to_completion(get_reserved_project, drive_root, project_id, strict=True)
        if entry is None:
            return JSONResponse({"error": f"unknown project: {project_id}"}, status_code=404)
        # All queue/binding comparisons use the canonical registry id.  The
        # lookup accepts a case-variant for compatibility, but cancellation must
        # not compare that raw route token against canonical task.project_id.
        project_id = str(entry.get("id") or project_id)
        from ouroboros.project_cleanup_context import MANAGED_PROJECT_IDS
        if project_id in MANAGED_PROJECT_IDS:
            return JSONResponse({'error': 'Managed habitat Projects are excluded from generic Close and cleanup', 'reason_code': 'managed_project'}, status_code=403)
        from ouroboros.gateway.client_contracts import ProjectCloseRequest
        from ouroboros.gateway.schema import validate_ingress
        body = await request.json() if await request.body() else {}
        errors = validate_ingress(body, ProjectCloseRequest)
        if errors:
            return JSONResponse({'error': errors[0], 'reason_code': 'invalid_cleanup'}, status_code=400)
        cleanup_request = body.get('cleanup')
        if cleanup_request is not None:
            cleanup_request = {**cleanup_request, 'system_repo_dir': str(getattr(request.app.state, 'repo_dir', ''))}
        fenced = await run_sync_to_completion(begin_project_deletion, drive_root, project_id, cleanup_request=cleanup_request)
        if fenced is None:
            return JSONResponse({"error": f"unknown project: {project_id}"}, status_code=404)
        chat_id = fenced.get("chat_id")
        _broadcast_projects_changed(project_id, chat_id)
        if str(fenced.get("lifecycle") or "") != PROJECT_TOMBSTONED:
            start_project_deletion(drive_root, project_id, chat_id)
        return JSONResponse({"ok": True, "project_id": project_id, "folder_untouched": cleanup_request is None})
    except Exception as exc:
        from ouroboros.project_management import ProjectManagementError
        if isinstance(exc, ProjectManagementError):
            return JSONResponse({'error': str(exc), 'reason_code': exc.reason, 'folder_untouched': True, 'cleanup_accepted': False}, status_code=exc.status_code)
        return json_exception(exc)


def _broadcast_projects_changed(project_id: str, chat_id: Any) -> None:
    try:
        from supervisor.message_bus import get_bridge

        get_bridge().broadcast({"type": "projects_changed", "project_id": project_id, "chat_id": chat_id})
    except Exception:
        log.debug("projects_changed broadcast failed for %s", project_id, exc_info=True)


async def api_fs_dirs(request: Request) -> JSONResponse:
    """GET /api/fs/dirs?path= — owner-facing SERVER-SIDE directory browser for the
    New Project attach picker (works in web/Docker where no native dialog exists).
    Lists DIRECTORIES only, confined to the owner's home tree (the same boundary the
    agent's user_files root uses), never file contents. Defaults to home."""
    try:
        import pathlib as _pathlib

        from ouroboros.tool_access import path_is_relative_to

        home = _pathlib.Path.home().resolve(strict=False)
        raw = str(request.query_params.get("path") or "").strip() or str(home)
        # Confinement is checked BEFORE any existence-dependent response (triad r4:
        # a strict resolve + 404 first made this an existence oracle for arbitrary
        # host paths — outside-home must always get the same confined error).
        base = _pathlib.Path(raw).expanduser().resolve(strict=False)
        if base != home and not path_is_relative_to(base, home):
            return JSONResponse({"error": "directory browsing is confined to the home tree"}, status_code=400)
        if not base.exists():
            return JSONResponse({"error": f"path does not exist: {raw}"}, status_code=404)
        if not base.is_dir():
            return JSONResponse({"error": f"not a directory: {raw}"}, status_code=400)
        entries = []
        try:
            children = sorted(base.iterdir(), key=lambda p: p.name.casefold())
        except PermissionError:
            return JSONResponse({"error": f"permission denied: {base}"}, status_code=403)
        for child in children:
            try:
                if not child.is_dir() or child.name.startswith("."):
                    continue
            except OSError:
                continue
            entries.append({
                "name": child.name,
                "path": str(child),
                "is_git": (child / ".git").exists(),
            })
        # base is confined to the home tree, so its parent is home or inside home.
        parent = str(base.parent) if base != home else ""
        return JSONResponse({
            "path": str(base),
            "parent": parent,
            "home": str(home),
            "dirs": entries[:500],
            # No-silent-truncation honesty: a >500-child dir tells the UI more exist.
            "truncated": len(entries) > 500,
        })
    except Exception as exc:
        return json_exception(exc)


async def api_project_from_task(request: Request) -> JSONResponse:
    """Create/get a project from an existing task and bind the task to it."""
    try:
        from ouroboros.project_facts import explicit_project_id_ok, sanitize_project_id
        from ouroboros.projects_registry import PROJECT_NAME_MAX, project_id_for_task
        from ouroboros.project_placement import move_task_to_project, placement_basis
        from supervisor import workers

        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
        task_id = str(body.get("task_id") or "").strip()
        if not task_id:
            return JSONResponse({"error": "task_id is required"}, status_code=400)
        raw_id = str(body.get("id") or body.get("project_id") or f"task-{task_id}").strip()
        if not explicit_project_id_ok(raw_id):
            return JSONResponse(
                {"error": f"id {raw_id!r} is not filesystem-clean (lowercase alphanumeric/_/-/., <=64 chars)"},
                status_code=400,
            )
        import asyncio
        drive_root = request_drive_root(request)
        origin = _owner_task_origin(drive_root, task_id)
        basis = await asyncio.to_thread(placement_basis, drive_root, task_id, sanitize_project_id(raw_id))
        bound = project_id_for_task(drive_root, task_id, strict=True)
        if bound and not str(body.get("name") or "").strip():
            outcome = move_task_to_project(
                drive_root, task_id, sanitize_project_id(raw_id), origin=origin, basis=basis,
                running=workers.RUNNING, pending=workers.PENDING, initiated_by="owner",
            )
            if isinstance(outcome.get("project"), dict):
                outcome = {**outcome, "project": _public_project_row(outcome["project"])}
            return JSONResponse(outcome)
        supplied_name = str(body.get("name") or "").strip()
        if len(supplied_name) > PROJECT_NAME_MAX:
            return JSONResponse(
                {"error": f"name must be <= {PROJECT_NAME_MAX} characters"},
                status_code=400,
            )
        # Keep separate name and canonical-dialogue channels: the short candidate is
        # capped, while source-ref lookup receives the full owner request. This avoids
        # silently identifying only a truncated fragment of the canonical message.
        full_hint = " ".join(str(body.get("objective_hint") or "").split())
        hint = full_hint
        if len(hint) > _MAX_DERIVED_NAME:
            hint = hint[: _MAX_DERIVED_NAME - 1].rstrip() + "…"
        owner_text = _owner_request_text(drive_root, task_id, full_hint)
        # LLM-first project name (Cluster B), with no human input and no extra LLM call
        # on the one-click path (owner P1): explicit caller name -> explicit task title
        # -> a title the proactive card namer already coined (both reused with ZERO extra
        # call) -> an inline bounded light-model call -> the heuristic (title/objective/
        # queue) -> the frontend's objective_hint (the owner's original request, for a
        # still in-progress DIRECT chat task with no server-side source yet) -> a neutral
        # "New project". Never the bare task id — the owner does not want names surfacing
        # as "task-…". The async namer folds the heuristic/hint candidates into its own
        # fail-soft fallback, so a missing key / timeout never blocks convert.
        if supplied_name:
            project_name, reason = supplied_name, "supplied"
        else:
            from ouroboros.project_naming import llm_project_name_async

            explicit_title = _explicit_task_title(drive_root, task_id)
            preset = _preset_suggested_name(drive_root, task_id)
            if explicit_title:
                project_name, reason = explicit_title, "explicit_task_title"
            elif preset:
                project_name, reason = preset, "preset_suggested_name"
            else:
                # A skill/system task carries no owner request text; give the namer an
                # explicit skill-derived candidate so the conversion never dead-ends at
                # the neutral "New project" (the async namer folds it into its fail-soft
                # heuristic, so a missing key / timeout still lands a real name).
                derived = _derive_project_name(drive_root, task_id)
                sys_name = _system_task_display_name(drive_root, task_id)
                llm_name = await llm_project_name_async(
                    owner_text,
                    fallback_candidates=[derived, sys_name, hint],
                    drive_root=drive_root,
                    task_id=task_id,
                )
                project_name = llm_name or sys_name or "New project"
                if not project_name or project_name == "New project":
                    reason = "anonymous_fallback"
                elif owner_text:
                    reason = "llm_or_owner_text"
                elif sys_name and project_name == sys_name:
                    reason = "system_task"
                elif derived and project_name == derived:
                    reason = "derived"
                else:
                    reason = "hint_or_fallback"
            project_name = _cap_name(project_name)
        outcome = move_task_to_project(
            drive_root, task_id, sanitize_project_id(raw_id), name=project_name or "New project",
            origin=origin, basis=basis, running=workers.RUNNING, pending=workers.PENDING, initiated_by="owner",
        )
        if outcome["project"].get("created"):
            _emit_naming_reason(drive_root, task_id, project_name, reason)
        if isinstance(outcome.get("project"), dict):
            outcome = {**outcome, "project": _public_project_row(outcome["project"])}
        return JSONResponse(outcome)
    except ProjectAdmissionError as exc:
        return JSONResponse({"error": str(exc), "reason_code": exc.reason}, status_code=409)
    except Exception as exc:
        return json_exception(exc)


__all__ = [
    "api_projects_catalog", "api_project_detail", "api_project_reopen",
    "api_project_cleanup_plan", "api_project_cleanup",
    "api_project_resource_add", "api_project_resource_detach",
    "api_fs_dirs",
    "api_project_delete",
    "api_project_from_task",
    "api_project_update",
    "api_projects_create",
    "api_projects_list",
]


async def api_project_cleanup_plan(request: Request) -> JSONResponse:
    """Recorded-target inspection, not authorization or a stable filesystem lease."""
    from ouroboros.project_cleanup import cleanup_plan_page
    from ouroboros.project_management import ProjectManagementError
    from ouroboros.gateway._helpers import run_sync_to_completion
    try:
        offset, limit = int(request.query_params.get('offset', '0')), int(request.query_params.get('limit', '25'))
    except ValueError:
        return JSONResponse({'error': 'offset and limit must be integers', 'reason_code': 'invalid_cleanup'}, status_code=400)
    try:
        result = await run_sync_to_completion(
            cleanup_plan_page, request_drive_root(request), str(request.path_params['project_id']),
            request.query_params.get('mode', 'complete'), getattr(request.app.state, 'repo_dir', None),
            offset=offset, limit=limit,
            query=request.query_params.get('query', ''), plan_sha256=request.query_params.get('plan_sha256', ''),
            inspect_bulk=True)
        return JSONResponse(result)
    except ProjectManagementError as exc:
        return JSONResponse({'error': str(exc), 'reason_code': exc.reason}, status_code=exc.status_code)
    except Exception as exc:
        return json_exception(exc)


async def api_project_cleanup(request: Request) -> JSONResponse:
    from ouroboros.project_cleanup import cleanup_execute
    from ouroboros.project_management import ProjectManagementError
    from ouroboros.gateway.client_contracts import ProjectCleanupRequest, ProjectCleanupControlRequest
    from ouroboros.gateway.schema import validate_ingress
    from ouroboros.gateway._helpers import run_sync_to_completion
    try:
        body = await request.json()
        errors = validate_ingress(body, ProjectCleanupControlRequest)
        if errors or ('action' in body and body != {'action': 'clear_pending'}):
            return JSONResponse({'error': errors[0] if errors else 'clear_pending must be the only cleanup action', 'reason_code': 'invalid_cleanup'}, status_code=400)
        if body == {'action': 'clear_pending'}:
            from ouroboros.project_cleanup_context import clear_pending_cleanup
            return JSONResponse(await run_sync_to_completion(clear_pending_cleanup, request_drive_root(request), str(request.path_params['project_id'])))
        errors = validate_ingress(body, ProjectCleanupRequest)
        if errors:
            return JSONResponse({'error': errors[0], 'reason_code': 'invalid_cleanup'}, status_code=400)
        result = await run_sync_to_completion(
            cleanup_execute, request_drive_root(request), str(request.path_params['project_id']),
            body['mode'], body['selections'], body['confirmations'], 'human',
            getattr(request.app.state, 'repo_dir', None),
            select_all_eligible=bool(body.get('select_all_eligible', False)),
            excluded_ids=body.get('excluded_ids') or [],
            targets_sha256=body.get('targets_sha256') or '')
        return JSONResponse(result)
    except ProjectManagementError as exc:
        return JSONResponse({'error': str(exc), 'reason_code': exc.reason}, status_code=exc.status_code)
    except ValueError:
        return JSONResponse({'error': 'body must be a JSON object', 'reason_code': 'invalid_cleanup'}, status_code=400)
    except Exception as exc:
        return json_exception(exc)
