"""Workspace-task admission SSOT (v6.58.0, slice 1).

ONE validator + room-workspace resolver shared by the surfaces that turn a
folder into a task's active workspace:

- ``gateway/tasks.py::api_tasks_create`` (the `/api/tasks` HTTP path),
- ``supervisor/workers.py::promote_chat_to_task`` (the in-agent promote/route
  path — previously a DEGRADED twin that set ``workspace_root`` as a raw string
  with no validation), and
- owner-selected Presence folders (local configuration and turn admission).

Two invariants this module enforces (BIBLE P3/P5):

1. **One admission path.** These surfaces call ``validate_workspace_root`` — the
   SAME folder + Git geometry + repo/data-overlap check — so they cannot drift.
2. **Loud fail over silent self_modification.** A task born in a project ROOM
   whose ``working_dir`` is SET-but-unusable (deleted/moved/invalid Git root)
   must fail LOUDLY at admission, never silently run workspace-less — a
   workspace-less task resolves to the ``self_modification`` tool profile over the
   system repo (``tool_access.active_tool_profile``), which is exactly the danger
   the projects feature exists to steer work AWAY from.

The heavy per-task preflight (git snapshot + toolchain probes) stays on the
creation surface that can afford it: the async gateway handler runs it inline;
the promote path runs it under a hard time cap (``resolve_room_workspace`` does
only the cheap registry read + folder validation, keeping the supervisor
event-drain thread responsive).
"""
from __future__ import annotations

import logging
import os
import pathlib
import subprocess
from typing import Any, Optional

from ouroboros.platform_layer import bootstrap_process_path

log = logging.getLogger(__name__)


class WorkspaceRootError(ValueError):
    """A workspace_root that is missing, overlapping, or has invalid Git geometry."""

    def __init__(self, message: str, *, overlap: tuple[str, str] = ("", "")) -> None:
        super().__init__(message)
        self.overlap = overlap


def has_git_metadata(root: pathlib.Path) -> bool:
    """Match Git's ancestor search, including an explicitly selected ceiling."""
    ceilings = {pathlib.Path(p).resolve() for p in
                os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep) if p}
    for parent in (root, *root.parents):
        if parent != root and parent in ceilings:
            break
        if (parent / ".git").exists() or (parent / ".git").is_symlink():
            return True
    return False


def validate_workspace_root(
    value: Any,
    *,
    system_repo_dir: Any,
    drive_root: Any,
    copy_source_area: Any = None,
) -> Optional[pathlib.Path]:
    """Return an existing ordinary folder or Git worktree root, ``None`` for
    empty input, or raise ``WorkspaceRootError``. Git is optional, but an
    existing repository must resolve to its worktree root, not a subdirectory.
    Repo/data overlap and broken addresses never become workspace-less tasks.

    ``copy_source_area`` is the one folder of runtime data a worktree child's copy SOURCE may lie in: the
    scheduling work's own task drive. The child writes its copy outside runtime data (its destination keeps
    ``subagent_worktrees._provision_git_copy``'s own refusal); only the copy's Git records reach the source's
    repository: a worktree entry and a branch, removed when the child's copy is retired, and the snapshot's
    objects, which that repository's own gc or the drive's pruning removes. Every other overlap still refuses.
    """
    from ouroboros.subagent_worktrees import _host_env

    text = str(value or "").strip()
    if not text:
        return None
    root = pathlib.Path(text).expanduser().resolve(strict=False)
    _refuse_protected_overlap(root, system_repo_dir=system_repo_dir, drive_root=drive_root, admitted=copy_source_area)
    if not root.exists() or not root.is_dir():
        raise WorkspaceRootError(f"workspace_root is not a directory: {text}")
    bootstrap_process_path()
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--is-bare-repository", "--show-toplevel"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
            env=_host_env(),
        )
    except Exception:
        res = None
    output = (res.stdout or "").strip() if res is not None else ""
    if output.splitlines()[:1] == ["true"]:
        raise WorkspaceRootError("workspace_root must be a Git worktree, not a bare repository")
    git_root_text = output.partition("\n")[2] if res is not None and res.returncode == 0 else ""
    git_root = pathlib.Path(git_root_text).resolve(strict=False) if git_root_text else None
    if git_root is None:
        # A failed probe must not reclassify an existing/broken Git worktree
        # as an ordinary folder (including linked worktrees with a .git file).
        if has_git_metadata(root):
            raise WorkspaceRootError("workspace_root Git worktree could not be resolved")
        return root
    if git_root != root:
        raise WorkspaceRootError(f"workspace_root must be the git worktree root: {git_root}")
    if copy_source_area and folders_overlap(root, pathlib.Path(drive_root)) == "inside":
        _refuse_foreign_git_store(root, system_repo_dir=system_repo_dir, drive_root=drive_root, area=copy_source_area)
    return root


def _refuse_foreign_git_store(root: pathlib.Path, *, system_repo_dir: Any, drive_root: Any, area: Any) -> None:
    """A source ``copy_source_area`` admitted keeps its Git directories (``--git-dir``, ``--git-common-dir``) in that
    area or outside runtime data: preparing the copy writes the child's branch, worktree entry and snapshot into them,
    and a ``gitdir:`` file in the area may name any repository. One in another place of runtime data refuses as that
    overlap. Read as the copy primitive reads them, with the service's repository-location variables removed
    (``subagent_worktrees._host_env``)."""
    from ouroboros.subagent_worktrees import _host_env

    for flag in ("--git-dir", "--git-common-dir"):  # one call each, as bytes: a folder name may hold a line break
        try:
            res = subprocess.run(["git", "rev-parse", flag], cwd=str(root), capture_output=True, timeout=5,
                                 env=_host_env())
        except (OSError, subprocess.SubprocessError) as exc:
            reason = type(exc).__name__
            raise WorkspaceRootError(f"workspace_root Git directories could not be resolved ({reason})") from exc
        if res.returncode != 0:
            detail = os.fsdecode(res.stderr or b"").strip() or f"exit {res.returncode}"
            raise WorkspaceRootError(f"workspace_root Git directories could not be resolved: {detail}")
        path = pathlib.Path(os.fsdecode((res.stdout or b"").removesuffix(b"\n")))
        git_dir = (path if path.is_absolute() else root / path).resolve(strict=False)
        label, side = _own_root_overlap(git_dir, system_repo_dir=system_repo_dir, drive_root=drive_root)
        in_area = label == "Ouroboros data drive" and side == "inside" and folders_overlap(git_dir, area) == "inside"
        if label and not in_area:
            raise WorkspaceRootError(f"workspace_root keeps its Git directory {git_dir} in the {label}",
                                     overlap=(label, side))


def kept_path(path: Any) -> pathlib.Path:
    """``path`` resolved without requiring existence."""
    return pathlib.Path(path).resolve(strict=False)


def _parts_within(child: tuple[str, ...], parent: tuple[str, ...]) -> bool:
    return len(child) >= len(parent) and child[:len(parent)] == parent


def folders_overlap(folder: Any, target: Any) -> str:
    """``"inside"`` when ``folder`` lies inside (or equals) ``target``, ``"around"`` when ``target``
    lies strictly inside ``folder``, else ``""``; compares both resolved and case-folded path parts."""
    left_p = kept_path(folder)
    right_p = kept_path(target)
    left = tuple(part.casefold() for part in left_p.parts)
    right = tuple(part.casefold() for part in right_p.parts)
    if left_p.is_relative_to(right_p) or _parts_within(left, right):
        return "inside"
    if right_p.is_relative_to(left_p) or _parts_within(right, left):
        return "around"
    return ""


def child_source_hint(exc: BaseException, *, operation: str = "in_place", own_task_drive: Any = "") -> str:
    """What works instead for a writing child's folder the guard refused for overlapping runtime data, worded for its
    geometry (``WorkspaceRootError.overlap``) and the ``operation`` that would use it: ``copy`` (a worktree child's copy
    source, which may lie in this work's own task drive ``own_task_drive``: ``validate_workspace_root``), ``in_place``
    (a child writing the folder itself) or ``delegated`` (a delegated writer, whose results land in the folder); else
    ``""``: every other refusal keeps its own text."""
    label, side = getattr(exc, "overlap", ("", ""))
    if label != "Ouroboros data drive" or side not in ("inside", "around"):
        return ""
    instead = ("start a worktree child (write_surface='self_worktree') from a Git copy in this work's own task drive "
               "instead, which writes its own copy outside runtime data and returns its patch")
    if side == "around":
        refused = ("A folder that holds runtime data cannot be a writing child's source, since its copy or its writes "
                   "would take runtime data in: put the exact revision in this work's own candidate that does not "
                   "overlap runtime data (prepare_self_change for Ouroboros's body, the project's own folder for "
                   "another repository) and start the child from it")
    elif operation == "copy" and own_task_drive:
        refused = (f"In runtime data a worktree child copies only from this work's own task drive ({own_task_drive}), "
                   "since preparing the copy writes the child's Git records (a worktree entry, a branch, the snapshot "
                   "commit) into the source's repository: clone the repository into that drive (a clone has its own "
                   "Git store, a copied .git pointer keeps the old one) and start the child from the clone")
    elif operation == "copy":
        refused = ("In runtime data a worktree child copies only from its work's own task drive, and this child has no "
                   "parent work whose drive answers: start it from a Git copy outside runtime data")
    elif operation == "delegated":
        refused = ("A delegated writer's results land in this folder (written in place, or applied back from its "
                   f"copy), and every writing child's writes stay outside runtime data: {instead}")
    else:
        refused = ("A child working in place writes this folder itself, and every writing child's writes stay outside "
                   f"runtime data: {instead}")
    return f". {refused}, or give a read-only child the exact files as input_files."


def _own_root_overlap(root: pathlib.Path, *, system_repo_dir: Any, drive_root: Any) -> tuple[str, str]:
    system_repo = pathlib.Path(system_repo_dir).resolve(strict=False)
    drive = pathlib.Path(drive_root).resolve(strict=False)
    for protected_root, label in ((system_repo, "Ouroboros system repo"), (drive, "Ouroboros data drive")):
        if side := folders_overlap(root, protected_root):
            return label, side
    return "", ""


def protected_overlap(root: pathlib.Path, *, system_repo_dir: Any, drive_root: Any) -> str:
    return _own_root_overlap(root, system_repo_dir=system_repo_dir, drive_root=drive_root)[0]


def _refuse_protected_overlap(root: pathlib.Path, *, system_repo_dir: Any, drive_root: Any,
                              admitted: Any = None) -> None:
    """Refuse ``root`` overlapping the system repo or the data drive; a folder inside ``admitted`` (a folder in the data
    drive, ``validate_workspace_root``'s ``copy_source_area``) passes the data drive's refusal alone."""
    label, side = _own_root_overlap(root, system_repo_dir=system_repo_dir, drive_root=drive_root)
    if (label == "Ouroboros data drive" and side == "inside" and admitted
            and folders_overlap(root, admitted) == "inside"):
        return
    if label:
        raise WorkspaceRootError(f"workspace_root must not overlap the {label}", overlap=(label, side))


# Sentinel: an explicit "no workspace" for a task born in a project room — distinct
# from an unset/empty value (which means "use the room's working_dir by default").
WORKSPACE_NONE = "none"


def resolve_room_workspace(
    *,
    drive_root: Any,
    system_repo_dir: Any,
    project_id: str,
    explicit_workspace: str = "",
    workspace_sentinel: str = "",
    project_admission: Optional[dict] = None,
) -> tuple[str, str]:
    """Resolve the workspace_root for a task born in a project room (promote/route).

    Precedence (P5 — the semantic "this work belongs to project X" is already the
    LLM's/owner's decision; this only supplies the room's folder as transport):

    - ``workspace_sentinel == "none"`` → no workspace (explicit opt-out), returns ("","").
    - an ``explicit_workspace`` the caller passed → validated and used as-is.
    - else the project's registered ``working_dir`` (if any) → validated and used.
    - else no workspace (a file-less project), returns ("","").

    Returns ``(workspace_root, error)``. ``error`` is non-empty when a workspace was
    REQUESTED (explicit path or a set project working_dir) but is unusable, AND when
    the project's registry entry cannot be READ at all — the caller MUST fail the task
    loudly rather than fall back to a workspace-less self_modification profile (the
    loud-fail invariant)."""
    if str(workspace_sentinel or "").strip().lower() == WORKSPACE_NONE:
        return "", ""

    requested = str(explicit_workspace or "").strip()
    source = "explicit workspace_root"
    if not requested and str(project_id or "").strip():
        try:
            from ouroboros.projects_registry import project_admission_view

            view = project_admission if project_admission is not None else project_admission_view(drive_root, project_id)
            project = view["project"]
            if project is None:
                raise ValueError("Registered Project is missing")
        except Exception as exc:
            # BIND-OR-LOUD-FAIL. "The registry could not be read" is NOT the same
            # fact as "this project has no working_dir", and collapsing the two was a
            # silent re-entry of the very regression this SSOT exists to kill: the
            # swallowed exception returned ("", "") — indistinguishable from a
            # file-less project — so admission continued and the task ran
            # workspace-less on the self_modification profile over the SYSTEM repo.
            # An unreadable registry is an error; the caller fails the task loudly.
            log.warning(
                "resolve_room_workspace: project registry read failed for %r", project_id, exc_info=True
            )
            return "", (
                f"project {project_id!r} registry entry is unreadable "
                f"({type(exc).__name__}: {exc}) — cannot determine the task's workspace"
            )
        requested = str(project.get("working_dir") or "").strip()
        source = f"project {project_id!r} working_dir"
    if not requested:
        return "", ""  # file-less project (or no working_dir): a non-workspace task

    try:
        resolved = validate_workspace_root(
            requested, system_repo_dir=system_repo_dir, drive_root=drive_root
        )
    except WorkspaceRootError as exc:
        # LOUD FAIL: a set-but-broken working_dir must never silently degrade to a
        # workspace-less (self_modification-profile) task over the system repo.
        return "", f"{source} is unusable: {exc}"
    return (str(resolved) if resolved else ""), ""


def workspace_repair_hint(
    *,
    ws_error: str,
    explicit_workspace: str = "",
    project_id: str = "",
    project_folder: str = "",
    presence: bool = False,
    retired_worktree: bool = False,
    drive_root: Any = None,
    system_repo_dir: Any = None,
) -> str:
    """The MODEL-facing repair for one refused workspace: the typed cause plus
    the one move that fixes it, following the SOURCE of the refused folder.

    ``resolve_room_workspace`` already types the source, so the repair follows
    it instead of sending the caller to a Projects setting the failure never
    read: a Presence profile's folder is fixed in the profile; a path the
    REQUEST named is re-promoted against the project's folder or with
    ``workspace='none'`` (a subfolder of the Ouroboros repository can never be a
    workspace, and a delegated-run worktree is gone once its run ends); a
    project ``working_dir`` — or a failed auto-provision — is fixed in Projects.
    The project folder is named only when the registry can be read; the
    worktree/repo facts are derived here unless the caller already knows them.
    Never raises; this text rides ``detail`` into the typed refusal.
    """
    cause = str(ws_error or "").strip().rstrip(".")
    if presence:
        return (
            f"The folder configured in the Presence profile is unusable: {cause}. "
            "Fix the Presence profile's workspace_root or clear it."
        )
    explicit = str(explicit_workspace or "").strip()
    if not explicit:
        return (
            f"{cause}. Fix the project's working folder (Projects → this project) "
            "or re-promote with workspace='none' for a folder-less task."
        )
    requested = pathlib.Path(explicit).expanduser()
    if system_repo_dir is not None:
        from ouroboros.tool_access import paths_overlap_casefold

        try:
            under_repo = paths_overlap_casefold(requested, pathlib.Path(system_repo_dir))
        except Exception:
            under_repo = False
            log.debug("workspace repair hint: repo-overlap check failed for %r", explicit, exc_info=True)
        if under_repo:
            return (
                f"{cause}. workspace_root must be a folder outside the Ouroboros repository, "
                "or empty (or workspace='none') to work in the repository itself."
            )
    if not retired_worktree:
        try:
            from ouroboros.config import get_subagent_worktree_root
            from ouroboros.tool_access_paths import path_is_relative_to

            retired_worktree = path_is_relative_to(requested, pathlib.Path(get_subagent_worktree_root()))
        except Exception:
            log.debug("workspace repair hint: worktree-root check failed for %r", explicit, exc_info=True)
    folder = str(project_folder or "").strip()
    if not folder and str(project_id or "").strip() and drive_root is not None:
        try:
            from ouroboros.projects_registry import get_project

            folder = str((get_project(drive_root, project_id) or {}).get("working_dir") or "").strip()
        except Exception:
            log.debug("workspace repair hint: project working_dir unreadable for %s", project_id, exc_info=True)
    named_folder = f" ({folder})" if folder else ""
    if retired_worktree:
        return (
            f"{cause}. That path is inside a delegated-run worktree, which is removed when "
            f"its run ends; re-promote with the project's folder{named_folder} or with workspace='none'."
        )
    return (
        f"{cause}. This task asked for {explicit} explicitly; re-promote it against the "
        f"project folder{named_folder} or with workspace='none' for a folder-less task."
    )


def room_chat_lens_dir(drive_root: Any, project_id: str, *, project_admission: Any = None) -> tuple[str, str]:
    """The selected folder for a direct conversation, with an availability note.

    Ordinary folders need no Git admission. A missing folder keeps its selected
    address so tools cannot fall back to the system repository; an unreadable
    registry instead returns a note without inventing an address.
    """
    pid = str(project_id or "").strip()
    if not pid:
        return "", ""
    try:
        from ouroboros.projects_registry import get_reserved_project

        # Strict: an unreadable registry is a note, never a folderless room (#1315).
        if isinstance(project_admission, dict) and project_admission.get("frozen") is True:
            from ouroboros.project_admission import validate_project_admission
            captured = validate_project_admission(project_admission)
            if captured["project_id"] != pid:
                raise ValueError("The captured Project does not match the direct turn")
            project = captured["project"] or {}
        else:
            project = get_reserved_project(drive_root, pid, strict=True) or {}
        if str(project.get("lifecycle") or "active") != "active":
            project = {}
        raw = str(project.get("working_dir") or "").strip()
    except Exception as exc:
        return "", (
            f"project {pid!r} registry entry is unreadable ({type(exc).__name__}: {exc}) — "
            "cannot determine the room's repository"
        )
    if not raw:
        return "", ""
    try:
        resolved = pathlib.Path(raw).expanduser().resolve(strict=False)
    except (OSError, ValueError, RuntimeError) as exc:
        return "", f"project {pid!r} working_dir is unusable: {type(exc).__name__}: {exc}"
    if not resolved.is_dir():
        return str(resolved), (
            f"project {pid!r} working_dir {raw} is unusable (missing or not a directory) — "
            "the selected folder remains the active target; fix or re-attach the folder"
        )
    return str(resolved), ""


def room_lens_applies(task: dict) -> bool:
    """Whether a room's folder (``room_chat_lens_dir``) is this direct turn's default.

    A room default never replaces a resource the work keeps: its own workspace, or a
    recorded ``system_repo``/``explicit_none`` intent. Ordinary direct turns record no
    intent; readmission records ``system_repo`` for placed body work (``project_placement``).
    """
    metadata = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
    intent = metadata.get("resource_intent") if isinstance(metadata.get("resource_intent"), dict) else {}
    return (bool(task.get("_is_direct_chat")) and not str(task.get("workspace_root") or "").strip()
            and intent.get("kind") not in {"system_repo", "explicit_none"})


def compose_workspace_block(
    *,
    workspace_root: Any,
    workspace_mode: str,
    memory_mode: str,
    workspace_preflight: dict,
) -> str:
    """Workspace orientation shared by gateway, promotion and scheduled admission.

    A folder supplies defaults, not task authority. Explicit scope stays in the
    owner's words and task/resource contracts; this renderer neither widens nor
    narrows it. Returns inner lines without the wrapper markers.
    """
    from ouroboros.workspace_preflight import render_workspace_preflight_summary

    return (
        f"workspace_root: {workspace_root}\n"
        f"workspace_mode: {workspace_mode or 'external'}\n"
        f"memory_mode: {memory_mode}\n"
        "This workspace is the default target for file, VCS and process tools. "
        "Use explicit root/cwd selectors for other task-authorized resources, including system_repo for authorized Ouroboros self-maintenance. "
        "A workspace binding does not grant access or override explicit owner, task or resource restrictions.\n"
        f"{render_workspace_preflight_summary(workspace_preflight)}\n"
        "Before editing, account for target-repo docs or root-level instructions if present.\n"
        "Project-local dependency installs are allowed in external workspace tasks; system/global installs are for runtime_mode=pro or cyber_pro and must be noninteractive.\n"
        "When work naturally splits into independent branches, or while a long build/download/test is running, use schedule_subagent for a focused parallel handoff instead of serializing every branch yourself.\n"
        "Before finalizing, re-read the original task and verify each explicit requirement through the interface/path/format/service the task names; do not treat a weaker surrogate self-test as completion.\n"
        "Final summaries belong in the final answer, not new repo markdown files unless requested.\n"
        "Task-local git is allowed when the task requires it (clone, branch, commit, push to task-local remotes); "
        "Ouroboros still protects its own repo/data paths. Git results use the preflight base; "
        "ordinary-folder work stays on site with captured output references, without a Git patch or full rollback promise.\n"
    )


def bounded_workspace_preflight(workspace_root: Any, *, timeout_sec: float = 8.0) -> dict:
    """Collect + summarize the workspace preflight under a HARD wall-clock cap.

    The promote path runs on the supervisor event-drain thread, which must stay
    responsive (the gateway path is an async handler and can afford the full run).
    The collection runs in a daemon thread; on timeout a DISCLOSED degraded summary
    is returned instead of blocking event delivery (P1 — the cut is visible, the
    task still admits). Never raises."""
    import threading

    result: dict = {}

    def _run() -> None:
        try:
            from ouroboros.workspace_preflight import (
                collect_workspace_preflight,
                summarize_workspace_preflight,
            )

            preflight = collect_workspace_preflight(pathlib.Path(str(workspace_root)))
            result["summary"] = summarize_workspace_preflight(preflight)
            result["preflight"] = preflight
        except Exception as exc:  # noqa: BLE001 — preflight is advisory context
            result["summary"] = {
                "schema_version": 1,
                "workspace_root": str(workspace_root),
                "error": f"{type(exc).__name__}: {exc}",
            }

    worker = threading.Thread(target=_run, name="room-workspace-preflight", daemon=True)
    worker.start()
    worker.join(timeout=max(1.0, float(timeout_sec)))
    if worker.is_alive() or "summary" not in result:
        return {
            "schema_version": 1,
            "workspace_root": str(workspace_root),
            "error": f"preflight exceeded {timeout_sec:.0f}s cap at admission; snapshot skipped (disclosed)",
        }
    return dict(result["summary"])
