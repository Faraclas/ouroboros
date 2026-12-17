"""Project catalog, logical hierarchy, content, reopen and contextual resources.

The registry is the sole durable source. Resources describe useful paths; they
never grant access, claim ownership, change cwd or participate in admission.
Detail reads observe filesystem/Git; location writes change configuration only.
"""
from __future__ import annotations

import os
import pathlib
import stat
import subprocess
import uuid
from typing import Any

from ouroboros import projects_registry as registry
from ouroboros.git_observation import host_git_env
from ouroboros.platform_layer import subprocess_hidden_kwargs
from ouroboros.project_closure import (
    backfill_closed_project_briefs,
    generate_closure_brief,
    write_closure_brief,
)
from ouroboros.utils import utc_now_iso


class ProjectManagementError(ValueError):
    def __init__(self, reason: str, detail: str, status_code: int = 400):
        super().__init__(detail)
        self.reason, self.status_code = reason, status_code


class ProjectContentConflict(ProjectManagementError):
    def __init__(self, current_content: dict[str, str]):
        super().__init__("project_content_conflict",
                         "Project description or notes changed; review the saved content before retrying", 409)
        self.current_content = dict(current_content)


class ProjectLocationConflict(ProjectManagementError):
    def __init__(self, current_location: dict):
        super().__init__("project_location_conflict",
                         "Starting folder or Project identity changed; review the saved location", 409)
        self.current_location = current_location


def project_location(row: dict) -> dict:
    """Exact default/routing basis; unrelated name/content/cognition never conflict."""
    return {key: row.get(key, "" if key != "routing_generation" else 0) for key in
            ("working_dir", "routing_generation", "routing_incarnation", "created_at")}


def update_project_location(drive_root: Any, project_id: str, *, working_dir: str,
                            expected_location: dict, system_repo_dir: Any) -> dict:
    """Validate an existing target, then CAS configuration only. No task is rebound.

    The normal generation fence rejects in-progress default preparation; frozen
    accepted/explicit work retains its resource and original identity. Filesystem
    validation is a point observation, not a promise the folder cannot disappear.
    """
    from ouroboros.project_sources import validate_attach_path
    from ouroboros.workspace_admission import validate_workspace_root, WorkspaceRootError

    if not isinstance(working_dir, str) or not isinstance(expected_location, dict):
        raise ProjectManagementError("invalid_project_location", "working_dir and expected_location are required")
    basis = project_location(_project(drive_root, project_id))
    if (expected_location.keys() != basis.keys()
            or any(type(expected_location[key]) is not type(value) for key, value in basis.items())
            or expected_location["routing_generation"] < 0):
        raise ProjectManagementError("invalid_project_location", "expected_location must contain the complete location basis")
    target = ""
    if working_dir.strip():
        path, error = validate_attach_path(working_dir, system_repo_dir=system_repo_dir, drive_root=drive_root)
        if error:
            raise ProjectManagementError("invalid_project_location", error)
        try:
            target = str(validate_workspace_root(path, system_repo_dir=system_repo_dir, drive_root=drive_root))
        except WorkspaceRootError as exc:
            raise ProjectManagementError("invalid_project_location", str(exc)) from exc
    from ouroboros.project_footprint import first_observation, append_observation
    observation = first_observation(target, source="location_selected", origin="pre_existing") if target else None
    pid = registry.sanitize_project_id(project_id)
    with registry._file_write_lock(registry._registry_path(drive_root)):
        data = registry._load(drive_root, strict=True, project_id=pid)
        row = next((item for item in data["projects"] if item["id"] == pid), None)
        if row is None:
            raise ProjectManagementError("project_not_found", f"Unknown project: {project_id}", 404)
        if row["lifecycle"] == registry.PROJECT_DELETING:
            raise ProjectManagementError("project_closing", "The Project is still closing", 409)
        if project_location(row) != expected_location:
            raise ProjectLocationConflict(project_location(row))
        if row.get("working_dir", "") != target or row.get("working_dir_configured") is not True:
            # Freeze the old legacy association BEFORE changing its projection source.
            row["resources"] = resources_for_project(row)
            if observation:
                append_observation(row, observation)
            row.pop("pending_source", None)
            row.update(working_dir=target, working_dir_configured=True,
                       routing_generation=row["routing_generation"] + 1)
            _view(row, projects=data["projects"])
            registry._save(drive_root, data)
        return _view(row, projects=data["projects"])


def _project(drive_root: Any, project_id: str) -> dict:
    row = registry.get_reserved_project(drive_root, project_id, strict=True)
    if row is None:
        raise ProjectManagementError("project_not_found", f"Unknown project: {project_id}", 404)
    return row


def resources_for_project(row: dict) -> list[dict]:
    # Absence means legacy projection; an explicit empty list means detached.
    if "resources" not in row:
        path = row.get("working_dir") or ""
        return ([{"id": "default", "path": path, "label": "Default working folder",
                  "added_at": str(row.get("created_at") or "")}] if path else [])
    resources = row["resources"]
    if (not isinstance(resources, list) or any(
            not isinstance(item, dict) or any(not isinstance(item.get(key), str) for key in
                                             ("id", "path", "label", "added_at"))
            or not item["id"] or not item["path"] for item in resources)):
        raise ValueError(f"Project {row['id']!r} has malformed contextual resources")
    if len({item["id"] for item in resources}) != len(resources):
        raise ValueError(f"Project {row['id']!r} has duplicate resource identities")
    return [dict(item) for item in resources]


def list_project_resources(drive_root: Any, project_id: str) -> list[dict]:
    """Return contextual paths, including closed rooms; never probe or grant them."""
    return resources_for_project(_project(drive_root, project_id))


def project_parent_id(row: dict) -> str:
    """Legacy absence is root; hierarchy is metadata, never execution authority."""
    parent = row.get("parent_id", "")
    if not isinstance(parent, str) or parent != registry.sanitize_project_id(parent):
        raise ProjectManagementError("invalid_project_parent", "parent_id must be a canonical project id or empty")
    return parent


def validate_project_parent(projects: list[dict], project_id: str, parent_id: Any) -> str:
    """Validate one proposed edge against committed rows; iterative, no depth cap.

    The caller holds the registry lock for writes. Only the proposed parent's
    ancestry is read: an unrelated branch never decides this room's eligibility.
    """
    parent = project_parent_id({"parent_id": parent_id})
    by_id = {row["id"]: row for row in projects}
    seen = {project_id}
    cursor = parent
    while cursor:
        if cursor in seen:
            raise ProjectManagementError("project_cycle", "A Project cannot be its own ancestor", 409)
        seen.add(cursor)
        row = by_id.get(cursor)
        if row is None:
            raise ProjectManagementError("invalid_project_parent", f"Unknown parent Project: {cursor}")
        if row.get("lifecycle", registry.PROJECT_ACTIVE) != registry.PROJECT_ACTIVE:
            raise ProjectManagementError("project_parent_inactive", "The parent Project must be active", 409)
        cursor = project_parent_id(row)
    return parent


def reparent_project(drive_root: Any, project_id: str, parent_id: str) -> dict:
    """Change only the logical edge; closed rooms may move, closing rooms may not."""
    pid = registry.sanitize_project_id(project_id)
    if not isinstance(project_id, str) or not pid or project_id.casefold() != pid:
        raise ProjectManagementError("invalid_project", "project_id must name an exact Project")
    with registry._file_write_lock(registry._registry_path(drive_root)):
        data = registry._load(drive_root, strict=True, project_id=pid)
        row = next((item for item in data["projects"] if item["id"] == pid), None)
        if row is None:
            raise ProjectManagementError("project_not_found", f"Unknown project: {project_id}", 404)
        if row["lifecycle"] == registry.PROJECT_DELETING:
            raise ProjectManagementError("project_closing", "The Project is still closing", 409)
        parent = validate_project_parent(data["projects"], pid, parent_id)
        changed = row.get("parent_id", "") != parent
        row["parent_id"] = parent
        view = _view(row, projects=data["projects"])
        if changed:
            registry._save(drive_root, data)
        return view


def check_new_project_parent(drive_root: Any, project_id: str, parent_id: str) -> None:
    """Reject invalid parent intent before source setup; create rechecks under lock."""
    data = registry._load(drive_root, strict=True, project_id="")
    validate_project_parent(data["projects"], project_id, parent_id)


def promote_project_children(projects: list[dict], project: dict) -> None:
    """First Close promotes immediate children atomically, never their subtrees.

    Called under the registry lock before the active→deleting save. The closing
    room retains its edge; retries/finalization/reopen do not reclaim children.
    """
    parent = project_parent_id(project)
    for row in projects:
        if row.get("parent_id", "") == project["id"]:
            row["parent_id"] = parent


def _content(row: dict) -> dict[str, str]:
    """Only absence is legacy empty content; malformed saved words stay unknown."""
    content = {key: row.get(key, "") for key in ("description", "notes")}
    for key, value in content.items():
        if not isinstance(value, str):
            raise ValueError(f"Project {row['id']!r} has malformed saved {key}")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(f"Project {row['id']!r} has malformed saved {key}") from exc
    return content


def validate_conversation_name(value: Any) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > 100
            or any(c in value for c in "\r\n\0")):
        raise ProjectManagementError("invalid_conversation_name", "Conversation name must be one nonempty line of at most 100 characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ProjectManagementError("invalid_conversation_name", "Conversation name must be valid Unicode") from exc
    return value


def conversation_name(row: dict) -> str:
    """Legacy rooms derive a label without applying new validation to their names."""
    if "external_conversation_name" in row:
        return row["external_conversation_name"]
    name = str(row.get("name") or "").replace("\0", " ")
    return " ".join(name.splitlines()).strip()[:100].rstrip() or row["id"]


def update_conversation_name(drive_root: Any, project_id: str, *, name: str, expected: str) -> dict:
    validate_conversation_name(name)
    if not isinstance(expected, str):
        raise ProjectManagementError("invalid_conversation_name", "Expected saved name must be a string")
    pid = registry.sanitize_project_id(project_id)
    with registry._file_write_lock(registry._registry_path(drive_root)):
        data = registry._load(drive_root, strict=True, project_id=pid)
        row = next((r for r in data["projects"] if r["id"] == pid), None)
        if row is None:
            raise ProjectManagementError("project_not_found", "Unknown project", 404)
        if row["lifecycle"] == registry.PROJECT_DELETING:
            raise ProjectManagementError("project_closing", "Project is closing", 409)
        if conversation_name(row) != expected:
            raise ProjectManagementError("conversation_name_conflict", "Saved conversation name changed; read it before retrying", 409)
        row["external_conversation_name"] = name
        registry._save(drive_root, data)
        return _view(row, projects=data["projects"])


def project_parent_path(row: dict, projects: dict[str, dict]) -> dict:
    """Current breadcrumb names from one snapshot; invalid legacy edges stay gaps."""
    path, seen, cursor = [], {row["id"]}, row.get("parent_id", "")
    while cursor:
        if not isinstance(cursor, str) or cursor in seen or cursor not in projects:
            return {"parent_path": list(reversed(path)), "parent_path_complete": False}
        seen.add(cursor)
        parent = projects[cursor]
        path.append({"id": cursor, "name": str(parent.get("name") or cursor)})
        if parent.get("lifecycle", registry.PROJECT_ACTIVE) != registry.PROJECT_ACTIVE:
            return {"parent_path": list(reversed(path)), "parent_path_complete": False}
        cursor = parent.get("parent_id", "")
    return {"parent_path": list(reversed(path)), "parent_path_complete": cursor == ""}


def _view(row: dict, *, include_notes: bool = True, projects: list[dict] | None = None,
          by_id: dict[str, dict] | None = None) -> dict:
    hierarchy = project_parent_path(row, by_id or {item["id"]: item for item in projects or [row]})
    view = {**row, **_content(row), "external_conversation_name": conversation_name(row), "parent_id": row.get("parent_id", ""), **hierarchy,
            "lifecycle_label": {"active": "active", "deleting": "closing",
                                "tombstoned": "closed"}[row["lifecycle"]],
            "route_to_discord": row.get("route_to_discord") is True,
            "resources": resources_for_project(row), "location": project_location(row)}
    view.pop("footprint", None)  # history is opt-in, never catalog/context bulk
    from ouroboros.project_cleanup_context import MANAGED_PROJECT_IDS
    view['cleanup_allowed'] = row['id'] not in MANAGED_PROJECT_IDS
    view.pop('cleanup_lease', None)
    view.pop('pending_source', None)
    if not include_notes:
        view.pop('cleanup_request', None)
        view.pop('cleanup_history', None)
        view.pop("notes")
    return view


def project_catalog(drive_root: Any, *, lifecycle: str = "all", q: str = "",
                    offset: int = 0, limit: int = 50, parent_id: str | None = None) -> dict:
    """A paginated management view; ordinary sidebar/list semantics stay separate."""
    if lifecycle not in {"all", "active", "closed"}:
        raise ProjectManagementError("invalid_catalog", "lifecycle must be all, active or closed")
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
        raise ProjectManagementError("invalid_catalog", "offset must be >=0; limit must be 1..200")
    needle = str(q).casefold().strip()
    if parent_id is not None:
        parent_id = project_parent_id({"parent_id": parent_id})
    rows = registry.list_reserved_projects(drive_root, strict=True)
    by_id = {row["id"]: row for row in rows}
    rows = [row for row in rows if (lifecycle == "all" or
            (row["lifecycle"] == registry.PROJECT_ACTIVE) == (lifecycle == "active"))
            and (not needle or needle in (
                " ".join(str(row.get(key) or "") for key in ("id", "name", "working_dir"))
                + " " + _content(row)["description"]).casefold())
            and (parent_id is None or row.get("parent_id", "") == parent_id)]
    total = len(rows)
    return {"projects": [_view(row, include_notes=False, by_id=by_id) for row in rows[offset:offset + limit]],
            "total": total, "offset": offset, "limit": limit, "has_more": offset + limit < total}


def update_project_content(drive_root: Any, project_id: str, *,
                           expected_content: Any, **updates: Any) -> dict:
    """CAS exact authored words under the registry lock; routing/activity stay untouched.

    Omitted fields survive, explicit empty strings clear. Active and settled-closed
    rooms accept content; a closing room never does. Legacy name/pin writes retain
    their separate active-only contract and cannot bypass this content comparison.
    """
    fields = {"description", "notes"}
    if not updates or updates.keys() - fields:
        raise ProjectManagementError("invalid_project_content", "description or notes is required")
    if not isinstance(expected_content, dict) or not fields <= expected_content.keys():
        raise ProjectManagementError(
            "invalid_project_content", "expected_content must contain description and notes")
    values = list(updates.values()) + [expected_content[key] for key in fields]
    if any(not isinstance(value, str) for value in values):
        raise ProjectManagementError(
            "invalid_project_content", "description, notes and their expected values must be strings")
    try:
        for value in values:
            value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ProjectManagementError(
            "invalid_project_content", "Project content must be valid UTF-8 text") from exc
    for key, value in updates.items():
        limit = 500 if key == "description" else 20000
        if len(value) > limit:
            raise ProjectManagementError(
                "invalid_project_content", f"{key} must be <= {limit} Unicode code points")
        if key == "description" and value and value.splitlines() != [value]:
            raise ProjectManagementError(
                "invalid_project_content", "description must be a single line")
    pid = registry.sanitize_project_id(project_id)
    with registry._file_write_lock(registry._registry_path(drive_root)):
        data = registry._load(drive_root, strict=True, project_id=pid)
        row = next((item for item in data["projects"] if item["id"] == pid), None)
        if row is None:
            raise ProjectManagementError("project_not_found", f"Unknown project: {project_id}", 404)
        if row["lifecycle"] == registry.PROJECT_DELETING:
            raise ProjectManagementError("project_closing", "The Project is still closing", 409)
        current = _content(row)
        if current != {key: expected_content[key] for key in fields}:
            raise ProjectContentConflict(current)
        row.update(updates)
        view = _view(row, projects=data["projects"])
        registry._save(drive_root, data)
        return view


def reopen_project(drive_root: Any, project_id: str) -> dict:
    """Reactivate a fully closed room with new routing identity, never old work."""
    from supervisor.queue_schedules import schedule_transaction
    from supervisor.schedule_lifecycle import pause_project_schedules

    pid = registry.sanitize_project_id(project_id)
    with schedule_transaction(pathlib.Path(drive_root)), registry._file_write_lock(registry._registry_path(drive_root)):
        data = registry._load(drive_root, strict=True, project_id=pid)
        row = next((item for item in data["projects"] if item["id"] == pid), None)
        if row is None:
            raise ProjectManagementError("project_not_found", f"Unknown project: {project_id}", 404)
        from ouroboros.project_cleanup_context import lease_live
        if lease_live(row.get('cleanup_lease')) or row.get('cleanup_request', {}).get('status') in {'pending', 'deferred'}:
            raise ProjectManagementError('cleanup_in_progress', 'Wait until cleanup finishes before reopening; if a saved request is stuck, POST action=clear_pending to the cleanup endpoint', 409)
        if row["lifecycle"] == registry.PROJECT_DELETING:
            raise ProjectManagementError("project_closing", "The Project is still closing; wait for quiescence", 409)
        if row["lifecycle"] == registry.PROJECT_ACTIVE:
            return _view(row, projects=data["projects"])
        _view(row)  # malformed content/context must not produce a half-reported transition
        # Pause before activation, including legacy tombstones; Close needs no schedule reads.
        paused = pause_project_schedules(pathlib.Path(drive_root), pid, row["chat_id"])
        if not paused["ok"]:
            raise ProjectManagementError("schedule_audit_incomplete", "Schedules paused; their audit publication is incomplete", 503)
        row.update(lifecycle=registry.PROJECT_ACTIVE, routing_incarnation=uuid.uuid4().hex,
                   routing_generation=row["routing_generation"] + 1, reopened_at=utc_now_iso(), delete_error="")
        registry._save(drive_root, data)
        return _view(row, projects=data["projects"])


def _resource_path(path: str) -> str:
    if not isinstance(path, str) or not path.strip() or "\0" in path:
        raise ProjectManagementError("invalid_resource", "A nonempty absolute path is required")
    text = path.strip()
    try:
        expanded = pathlib.Path(text).expanduser()
    except RuntimeError as exc:
        raise ProjectManagementError("invalid_resource", str(exc)) from exc
    if not expanded.is_absolute():
        raise ProjectManagementError("invalid_resource", "A resource path must be absolute (or start with ~)")
    # Store the authored spelling faithfully. No existence/association whitelist.
    return text


def _path_identity(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.expanduser(path)))


def _edit_resource(drive_root: Any, project_id: str, *, path: str = "", label: str = "",
                   resource_id: str = "", detach: bool = False, inspect: bool = True) -> dict:
    from ouroboros.project_footprint import first_observation, append_observation
    observation = first_observation(path, source="resource_attached", origin="unknown", inspect=inspect) if not detach else None
    pid = registry.sanitize_project_id(project_id)
    with registry._file_write_lock(registry._registry_path(drive_root)):
        data = registry._load(drive_root, strict=True, project_id=pid)
        row = next((item for item in data["projects"] if item["id"] == pid), None)
        if row is None:
            raise ProjectManagementError("project_not_found", f"Unknown project: {project_id}", 404)
        if row["lifecycle"] == registry.PROJECT_DELETING:
            raise ProjectManagementError("project_closing", "The Project is still closing", 409)
        resources = resources_for_project(row)
        if detach:
            if not any(item["id"] == resource_id for item in resources):
                raise ProjectManagementError("resource_not_found", f"Unknown resource: {resource_id}", 404)
            resources = [item for item in resources if item["id"] != resource_id]
        else:
            if any(_path_identity(item["path"]) == _path_identity(path) for item in resources):
                return _view(row, projects=data["projects"])  # same path in another room is independently valid
            resources.append({"id": uuid.uuid4().hex, "path": path, "label": label, "added_at": utc_now_iso()})
            append_observation(row, observation)
        row["resources"] = resources
        view = _view(row, projects=data["projects"])
        registry._save(drive_root, data)
        return view


def add_project_resource(drive_root: Any, project_id: str, path: str, label: str = "", *, inspect: bool = True) -> dict:
    if not isinstance(label, str):
        raise ProjectManagementError("invalid_resource", "label must be a string")
    return _edit_resource(drive_root, project_id, path=_resource_path(path), label=label.strip(), inspect=inspect)


def detach_project_resource(drive_root: Any, project_id: str, resource_id: str) -> dict:
    return _edit_resource(drive_root, project_id, resource_id=resource_id, detach=True)


def _git_observation(path: pathlib.Path) -> dict:
    result = {"status": "unavailable", "branch": "", "head": "", "root": ""}
    options = dict(capture_output=True, timeout=2,
                   env={**host_git_env(), "GIT_TERMINAL_PROMPT": "0"}, **subprocess_hidden_kwargs())
    try:
        # Bounded read-only Git probes handle linked worktrees and bare repos.
        probe = subprocess.run(["git", "-C", str(path), "rev-parse", "--is-inside-work-tree",
                                "--is-bare-repository", "--absolute-git-dir"],
                               **options)
        if probe.returncode:
            error = os.fsdecode(probe.stderr or b"Git probe failed").strip()
            if "not a git repository" in error.lower():
                return {**result, "status": "not_repository"}
            return {**result, "error": error}
        root = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                              **options)
        branch = subprocess.run(["git", "-C", str(path), "symbolic-ref", "--quiet", "--short", "HEAD"],
                                **options)
        head = subprocess.run(["git", "-C", str(path), "rev-parse", "--verify", "HEAD"],
                              **options)
        return {"status": "repository", "root": os.fsdecode(root.stdout).removesuffix('\n') if root.returncode == 0 else str(path),
                "branch": os.fsdecode(branch.stdout).strip() if branch.returncode == 0 else "",
                "head": os.fsdecode(head.stdout).strip() if head.returncode == 0 else ""}
    except (OSError, subprocess.SubprocessError) as exc:
        return {**result, "error": f"{type(exc).__name__}: {exc}"}


def observe_resource(path: str) -> dict:
    """Fresh read-only facts; missing and failed observation are not the same."""
    empty_git = {"status": "not_repository", "branch": "", "head": "", "root": ""}
    try:
        target = pathlib.Path(path).expanduser()
        mode = target.stat().st_mode
    except FileNotFoundError:
        return {"status": "missing", "kind": "unknown", "git": empty_git}
    except (OSError, ValueError, RuntimeError) as exc:
        return {"status": "unavailable", "kind": "unknown",
                "git": {**empty_git, "status": "unavailable"}, "error": f"{type(exc).__name__}: {exc}"}
    kind = "directory" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else "unknown"
    return {"status": "available", "kind": kind,
            "git": _git_observation(target) if kind == "directory" else empty_git}


def project_detail_view(drive_root: Any, project_id: str, *, resource_preview: bool = False,
                        system_repo_dir: Any = None, inspect_resource: str = "") -> dict:
    pid = registry.sanitize_project_id(project_id)
    # Validate routing only on the addressed room. Breadcrumbs use raw
    # neighbours from that SAME capture, not their execution authority.
    projects = registry._load(drive_root, strict=True, project_id=pid)["projects"]
    project = next((row for row in projects if row["id"] == pid), None)
    if project is None:
        raise ProjectManagementError("project_not_found", f"Unknown project: {project_id}", 404)
    row = _view(project, projects=projects)
    observations = {}
    def observe(path):
        identity = _path_identity(path)
        if identity not in observations:
            observations[identity] = observe_resource(path)
        return observations[identity]
    row["location"] = project_location(row)
    row["working_dir_observation"] = observe(row["working_dir"]) if row.get("working_dir") else None
    row["resources"] = [{**item, "observation": observe(item["path"])} for item in row["resources"]]
    result = {"project": row}
    if resource_preview:
        from ouroboros.project_footprint import view, generated_targets
        result["resource_preview"] = _resource_preview(projects, row, drive_root, system_repo_dir)
        result["resource_preview"]["footprint"] = {**view(project), "generated": generated_targets(drive_root, project_id)}
    if inspect_resource:
        from ouroboros.project_footprint import inspect_target
        result["resource_inspection"] = inspect_target(drive_root, project_id, inspect_resource)
    return result


def project_detail(drive_root: Any, project_id: str) -> dict:
    """Existing detail consumer; opt-in preview work never runs on this path."""
    return project_detail_view(drive_root, project_id)["project"]


def _preview_identity(path: str) -> dict:
    """Observe registered paths only. No walk, content read, Git write or retention call."""
    try:
        resolved = pathlib.Path(path).expanduser().resolve(strict=True)
        info = resolved.stat()
        return {"resolved_path": str(resolved), "identity_status": "available",
                "inode": (info.st_dev, info.st_ino)}
    except FileNotFoundError:
        status = "missing"
    except (OSError, RuntimeError, ValueError):
        status = "unavailable"
    # Failed resolution supplies spelling overlap only, never physical proof.
    try:
        spelling = str(pathlib.Path(path).expanduser().resolve(strict=False))
    except (OSError, RuntimeError, ValueError):
        spelling = _path_identity(path)
    return {"resolved_path": spelling, "identity_status": status, "inode": None}


def _preview_overlap(left: dict, right: dict, components=None) -> str:
    # Callers doing many comparisons may share parsing within one observation.
    # Physical identity and overlap semantics stay owned here, not in each view.
    if components is None:
        components = {}
    for path in (left['resolved_path'], right['resolved_path']):
        if path not in components:
            components[path] = pathlib.Path(os.path.normcase(path)).parts
    a, b = components[left['resolved_path']], components[right['resolved_path']]
    if a == b or (left["inode"] is not None and left["inode"] == right["inode"]):
        return "same"
    # is_relative_to also walks .parents on Python 3.14; compare the components
    # directly, preserving platform case/anchor semantics without ancestor objects.
    if b[:len(a)] == a:
        return "contains"
    if a[:len(b)] == b:
        return "inside"
    return ""


def _resource_preview(projects: list, project: dict, drive_root: Any, system_repo_dir: Any) -> dict:
    """One registry capture, uncapped registered references; no eligibility or loss estimate.

    Resolution/stat are sequential observations, not custody or stable handles.
    Denied/missing aliases leave gaps; unregistered locations are outside coverage.
    """
    identities, references, gaps = {}, [], []
    def identity(path):
        if path not in identities:
            identities[path] = _preview_identity(path)
        return identities[path]
    for row in projects:
        try:
            resources = resources_for_project(row)
        except (ProjectManagementError, ValueError) as exc:
            gaps.append(f"{row['id']}: {exc}")
            resources = []
        paths = [(item["path"], item["id"]) for item in resources]
        default = row.get("working_dir", "")
        if not isinstance(default, str):
            gaps.append(f"{row['id']}: invalid starting folder")
        elif default:
            paths.append((default, "starting_folder"))
        for path, resource_id in paths:
            if not isinstance(path, str) or not path:
                gaps.append(f"{row['id']}: invalid registered path")
                continue
            observed = identity(path)
            if observed["identity_status"] != "available":
                gaps.append(f"{row['id']}: {path}: {observed['identity_status']}")
            references.append((row["id"], row.get("name") or row["id"], resource_id, path, observed))
    runtime = [identity(str(path)) for path in (drive_root, system_repo_dir) if path]
    targets = []
    resources = list(project["resources"])
    if project.get("working_dir") and not any(item["path"] == project["working_dir"] for item in resources):
        resources.append({"id": "starting_folder", "path": project["working_dir"], "label": "Starting folder"})
    for item in resources:
        observed = identity(item["path"])
        related = []
        for pid, name, rid, path, other in references:
            relation = _preview_overlap(observed, other)
            if relation:
                related.append({"project_id": pid, "project_name": name, "resource_id": rid,
                                "path": path, "relation": relation,
                                "identity_verified": observed["identity_status"] == other["identity_status"] == "available"})
        targets.append({"resource_id": item["id"], "path": item["path"], "label": item.get("label", ""),
                        "resolved_path": observed["resolved_path"], "identity_status": observed["identity_status"],
                        "runtime_overlap": any(_preview_overlap(observed, other) for other in runtime),
                        "references": related})
    return {"observed_at": utc_now_iso(), "targets": targets, "gaps": list(dict.fromkeys(gaps)),
            "coverage": "Registered resource and starting-folder paths only; sequential resolution/stat. "
                        "No directory contents, backups, sizes, unique work or live-use custody inspected."}
