"""Low-level git plumbing shared by the git tool owners.

Runtime-mode projection, git error sanitisation, staging hygiene, the
cross-process git lock, and resolved-binding path projections live here.
The ``ouroboros/tools/git.py`` facade re-exports these definitions. Shared
helpers are read through the call-time handle ``_git()`` so the facade binding
stays the one tests monkeypatch.
"""

from __future__ import annotations

import os
import pathlib
import re

from ouroboros.tools.tool_result import ToolResult, _publish_tool_result
import subprocess
import time
from typing import Any, Dict, List, Optional, Sequence

from ouroboros.tools.registry import ToolContext
from ouroboros.tool_access import ResolvedResourceBinding
from ouroboros.utils import utc_now_iso


def _git():
    """The parent module, read at call time.

    The parent owns the rebindable module state and the members tests
    monkeypatch there; reading them through the module at each call keeps
    one binding, where a from-import would freeze the value this leaf saw
    at import time.
    """
    from ouroboros.tools import git

    return git


def _current_runtime_mode() -> str:
    try:
        return _git().get_runtime_mode()
    except Exception:
        return "advanced"


def _protected_paths_block_message(paths, *, runtime_mode: str, action: str) -> str:
    rendered = _git().format_protected_paths(paths)
    return (
        f"⚠️ CORE_PROTECTION_BLOCKED: runtime_mode={runtime_mode!r} refuses "
        f"to {action} protected Ouroboros core/contract/release path(s): {rendered}. "
        "Use runtime_mode='pro' or 'cyber_pro' and pass the normal panel review before "
        "committing protected surfaces."
    )


def _sanitize_git_error(msg: str) -> str:
    return re.sub(r"(https?://)([^@\s]+@)", r"\1<redacted>@", msg)


def _publish_git_error(ctx: ToolContext, text: str) -> str:
    """Publish one structurally known Git terminal without changing public text."""
    return _publish_tool_result(
        ctx,
        ToolResult(status="ok", code="GIT_ERROR", text=text),
    )


def _publish_review_blocked(ctx: ToolContext, text: str) -> str:
    """Publish one reviewer-finding rejection without relabelling other blocks."""
    return _publish_tool_result(
        ctx,
        ToolResult(status="ok", code="REVIEW_BLOCKED", text=text),
    )


_BINARY_EXTENSIONS = frozenset({
    ".so", ".dylib", ".dll", ".a", ".lib", ".o", ".obj",
    ".pyc", ".pyo", ".whl", ".egg",
})


def _ensure_gitignore(repo_dir) -> None:
    gi = pathlib.Path(repo_dir) / ".gitignore"
    if not gi.exists():
        _git().write_text(gi, "__pycache__/\n*.pyc\n*.pyo\n*.so\n*.dylib\n*.dll\n"
                       "*.dist-info/\nbase_library.zip\n.DS_Store\n")  # atomic (G)


def _unstage_binaries(repo_dir) -> List[str]:
    try:
        staged = _git().run_cmd(["git", "diff", "--cached", "--name-only"], cwd=repo_dir)
    except Exception:
        return []
    removed = []
    for f in staged.strip().splitlines():
        f = f.strip()
        if f and pathlib.Path(f).suffix.lower() in _git()._BINARY_EXTENSIONS:
            try:
                _git().run_cmd(["git", "reset", "HEAD", "--", f], cwd=repo_dir)
                removed.append(f)
            except Exception:
                pass
    return removed


def _acquire_git_lock(ctx: ToolContext, timeout_sec: int = 120) -> pathlib.Path:
    lock_dir = ctx.drive_path("locks")
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / "git.lock"
    fd = _git().acquire_exclusive_file_lock(
        lock_path,
        timeout_sec=float(timeout_sec),
        stale_sec=600.0,
        metadata=f"locked_at={utc_now_iso()}\n",
        poll_sec=0.5,
    )
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
        return lock_path
    raise TimeoutError(f"Git lock not acquired within {timeout_sec}s: {lock_path}")


def _release_git_lock(lock_path: pathlib.Path) -> None:
    _git().unlink_lockfile(lock_path)


def _binding_repo_rel(binding: ResolvedResourceBinding) -> str:
    return binding.target_path.relative_to(binding.base_path).as_posix()


def _binding_targets_system_repo(ctx: ToolContext, binding: ResolvedResourceBinding) -> bool:
    return binding.base_path.resolve(strict=False) == _git().system_repo_dir_for(ctx).resolve(strict=False)


_CONFLICT_START_RE = re.compile(br"^<{7,}(?:[ \t\r]|$)", re.MULTILINE)
_CONFLICT_END_RE = re.compile(br"^>{7,}(?:[ \t\r]|$)", re.MULTILINE)


def blob_has_conflict_markers(blob: bytes) -> bool:
    """Return True when non-binary *blob* carries a Git conflict start or end marker line (>=7 chars)."""
    if not blob or b"\0" in blob:
        return False
    return bool(_CONFLICT_START_RE.search(blob) or _CONFLICT_END_RE.search(blob))


def parse_cat_file_batch(raw: bytes, paths: Sequence[bytes]) -> tuple[Optional[Dict[bytes, bytes]], bytes]:
    """Parse one ``git cat-file --batch`` stdout buffer for *paths*."""
    blobs: Dict[bytes, bytes] = {}
    cursor = 0
    for path in paths:
        header_end = raw.find(b"\n", cursor)
        if header_end < 0:
            return None, path
        header = raw[cursor:header_end].split(b" ")
        if len(header) != 3 or header[1] != b"blob":
            return None, path
        try:
            size = int(header[2])
        except ValueError:
            return None, path
        blob_start = header_end + 1
        blob_end = blob_start + size
        if blob_end >= len(raw) or raw[blob_end:blob_end + 1] != b"\n":
            return None, path
        blobs[path] = raw[blob_start:blob_end]
        cursor = blob_end + 1
    return blobs, b""


def _default_git_bytes_runner(
    cmd: List[str], *, cwd: str, input_data: Optional[bytes] = None,
) -> tuple[int, bytes, bytes]:
    from ouroboros.git_observation import host_git_env

    try:
        proc = subprocess.run(
            cmd, cwd=cwd, input=input_data, capture_output=True, timeout=60, env=host_git_env(),
        )
        return proc.returncode, proc.stdout or b"", proc.stderr or b""
    except (OSError, subprocess.SubprocessError):
        return 1, b"", b""


def _git_nul_paths(repo_dir: pathlib.Path, args: Sequence[str]) -> List[str]:
    rc, out, err = _default_git_bytes_runner(["git", "--no-optional-locks", *args], cwd=str(repo_dir))
    if rc != 0:
        detail = err.decode("utf-8", "replace").strip()
        raise RuntimeError(detail or f"git {args[0]} failed")
    return [os.fsdecode(p) for p in out.split(b"\0") if p]


def scan_staged_conflict_markers(
    repo_dir: pathlib.Path, *, runner=None,
) -> tuple[Optional[List[str]], bytes, bool]:
    """Scan staged blobs for conflict markers; returns ``(bad_paths, failed_path, list_failed)``."""
    run = runner or _default_git_bytes_runner
    cwd = str(repo_dir)
    rc_n, names_raw, _ne = run(
        ["git", "diff", "--cached", "--name-only", "-z", "--diff-filter=ACMRTUXB"], cwd=cwd,
    )
    if rc_n != 0 or not isinstance(names_raw, bytes):
        return None, b"", True
    paths = [p for p in names_raw.split(b"\0") if p]
    if not paths:
        return [], b"", False
    batch_paths = [p for p in paths if b"\n" not in p]
    blobs: Dict[bytes, bytes] = {}
    if batch_paths:
        rc_b, raw_b, _be = run(
            ["git", "cat-file", "--batch"], cwd=cwd,
            input_data=b"".join(b":0:" + p + b"\n" for p in batch_paths),
        )
        if rc_b != 0 or not isinstance(raw_b, bytes):
            return None, batch_paths[0], False
        parsed, failed = parse_cat_file_batch(raw_b, batch_paths)
        if parsed is None:
            return None, failed, False
        blobs.update(parsed)
    for path in (p for p in paths if b"\n" in p):
        rc_s, blob_raw, _se = run(["git", "show", f":0:{os.fsdecode(path)}"], cwd=cwd)
        if rc_s != 0 or not isinstance(blob_raw, bytes):
            return None, path, False
        blobs[path] = blob_raw
    return [os.fsdecode(p) for p in paths if blob_has_conflict_markers(blobs.get(p, b""))], b"", False


def staged_conflict_marker_paths(repo_dir: pathlib.Path) -> tuple[Optional[List[str]], str]:
    """Return staged paths containing conflict markers, or ``(None, failed_path)`` on inspection failure."""
    bad, failed, list_failed = scan_staged_conflict_markers(repo_dir)
    if bad is None:
        return None, "" if list_failed else os.fsdecode(failed)
    return bad, ""


def check_unmerged_conflict_markers(
    ctx: ToolContext, commit_message: str, commit_start: float, unmerged_paths: Sequence[str],
) -> Optional[Dict[str, Any]]:
    """Fail closed before staging if any existing unmerged worktree file still has conflict markers."""
    if not unmerged_paths or not _git().review_enforcement_blocks("blocking"):
        return None
    repo = pathlib.Path(ctx.repo_dir)
    bad: List[str] = []
    for rel in unmerged_paths:
        target = repo / rel
        if target.is_symlink() or not target.is_file():
            continue
        try:
            blob = target.read_bytes()
        except OSError as exc:
            return {
                **_git()._review_cycle_infra_failure(
                    ctx, commit_message, commit_start,
                    _publish_git_error(ctx, f"⚠️ GIT_ERROR (conflict-markers): {_sanitize_git_error(str(exc))}"),
                ),
                "preserve_index": True,
            }
        if blob_has_conflict_markers(blob):
            bad.append(rel)
    if not bad:
        return None
    msg = (
        "⚠️ PREFLIGHT_BLOCKED: unresolved conflict markers remain in: "
        + ", ".join(bad[:20])
        + " — remove every <<<<<<< / ======= / >>>>>>> before committing."
    )
    _git()._record_commit_attempt(
        ctx, commit_message, "blocked", block_reason="preflight",
        block_details=msg, duration_sec=time.time() - commit_start, phase="preflight",
    )
    return {"status": "blocked", "block_reason": "preflight", "message": msg, "preserve_index": True}


def unmerged_paths_in(repo_dir: pathlib.Path, merge_heads: Sequence[str]) -> List[str]:
    """Return sorted unmerged paths when a merge is active."""
    if not merge_heads:
        return []
    return sorted(dict.fromkeys(_git_nul_paths(repo_dir, ["diff", "--name-only", "--diff-filter=U", "-z"])))


def check_partial_merge_paths(
    repo_dir: pathlib.Path, merge_heads: Sequence[str], unmerged_paths: Sequence[str], safe_paths: Sequence[str],
    *, reviewed_tree_sha: str = "",
) -> str:
    """Return missing merged/unmerged paths when explicit *safe_paths* omits part of an active merge."""
    from ouroboros.mutation_attribution import _git_status_paths, active_merge_result_paths

    unmerged_set = set(unmerged_paths)
    required = set(unmerged_set) | active_merge_result_paths(
        repo_dir, merge_heads, filter_acmr=False, extra_tree_sha=reviewed_tree_sha,
    )
    incoming_present = active_merge_result_paths(
        repo_dir, merge_heads, filter_acmr=True, extra_tree_sha=reviewed_tree_sha,
    )
    missing = required - {""} - set(safe_paths)
    if missing:
        dirty = set(_git_status_paths(repo_dir, pathspec=sorted(missing), include_ignored=False))
        ignored_incoming = [p for p in sorted((missing & incoming_present) - dirty) if (repo_dir / p).is_file() or (repo_dir / p).is_symlink()]
        if ignored_incoming:
            dirty.update(_git_status_paths(repo_dir, pathspec=ignored_incoming, include_ignored=True))
        missing = (missing & unmerged_set) | (missing & dirty)
    if not missing:
        return ""
    return "⚠️ GIT_PARTIAL_MERGE_BLOCKED: include all merged paths in paths before committing: " + ", ".join(sorted(missing))


def _ignored_merge_paths(repo_dir: pathlib.Path, candidates: Sequence[str]) -> List[str]:
    existing = [p for p in candidates if (repo_dir / p).is_file() or (repo_dir / p).is_symlink()]
    if not existing:
        return []
    rows = _git_nul_paths(
        repo_dir,
        ["status", "--porcelain=v1", "-z", "--ignored", "--untracked-files=all", "--", *(f":(literal){p}" for p in existing)],
    )
    return [row[3:] for row in rows if row.startswith("!! ")]


def staged_conflict_marker_preflight(repo_dir: pathlib.Path, ctx: Optional[ToolContext] = None) -> Optional[str]:
    """Reject staged conflict markers when a merge commit (``MERGE_HEAD``) is in progress."""
    from ouroboros.git_observation import host_git_env

    probe = subprocess.run(
        ["git", "--no-optional-locks", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        cwd=str(repo_dir), capture_output=True, text=True, timeout=10, env=host_git_env(),
    )
    if probe.returncode != 0:
        return None
    bad, failed = staged_conflict_marker_paths(repo_dir)
    if ctx is not None and not failed:
        try:
            tree_sha = _git().run_cmd(["git", "write-tree"], cwd=str(repo_dir)).strip()
        except Exception:
            tree_sha = ""
        if tree_sha:
            ctx._last_staged_marker_scan = (
                str(repo_dir.resolve()), tree_sha, list(bad) if bad is not None else None,
            )
    if bad is None:
        detail = f" ({failed})" if failed else ""
        return f"⚠️ PREFLIGHT_UNAVAILABLE: could not inspect staged files for conflict markers{detail}."
    if not bad:
        return None
    msg = (
        "⚠️ PREFLIGHT_BLOCKED: unresolved conflict markers remain in: "
        + ", ".join(bad[:20])
        + " — remove every <<<<<<< / ======= / >>>>>>> before committing."
    )
    if ctx is not None and not _git().review_enforcement_blocks("blocking"):
        from ouroboros.tools.review import _handle_review_block_or_warning
        ctx._last_review_block_reason = "preflight"
        _handle_review_block_or_warning(ctx, True, msg, "")
        return None
    return msg


def stage_selected_paths(
    repo_dir: pathlib.Path, merge_heads: Sequence[str], safe_paths: Optional[Sequence[str]], deleted: set[str],
    *, reviewed_tree_sha: str = "",
) -> None:
    """Stage selected paths (or ``-A``), partitioning merge-required ignored additions cleanly."""
    from ouroboros.mutation_attribution import active_merge_result_paths

    delta = active_merge_result_paths(
        repo_dir, merge_heads, filter_acmr=True, extra_tree_sha=reviewed_tree_sha,
    )
    if safe_paths is None:
        _git().run_cmd(["git", "add", "-A"], cwd=repo_dir)
        ignored = _ignored_merge_paths(repo_dir, sorted(delta)) if delta else []
        if ignored:
            _git().run_cmd(["git", "add", "-f", "--", *(f":(literal){p}" for p in ignored)], cwd=repo_dir)
        return
    present = {p for p in safe_paths if (repo_dir / p).exists() or (repo_dir / p).is_symlink()}
    absent = [p for p in safe_paths if p not in present and p not in deleted]
    indexed_absent = (
        set(_git_nul_paths(repo_dir, ["ls-files", "-z", "--", *(f":(literal){p}" for p in absent)]))
        if absent else set()
    )
    to_add = [p for p in safe_paths if p in present or p in indexed_absent]
    ignored = set(_ignored_merge_paths(repo_dir, [p for p in to_add if p in delta and p in present])) if delta else set()
    normal = [p for p in to_add if p not in ignored]
    forced = [p for p in to_add if p in ignored]
    if normal:
        _git().run_cmd(["git", "add", "--", *(f":(literal){p}" for p in normal)], cwd=repo_dir)
    if forced:
        _git().run_cmd(["git", "add", "-f", "--", *(f":(literal){p}" for p in forced)], cwd=repo_dir)


def managed_marker_check_for(ctx: ToolContext, post_fingerprint: Dict[str, Any]) -> tuple[bool, str]:
    """Reuse exact-tree preflight marker scan when unpatched, else run managed marker check."""
    from supervisor.update_merge import managed_assisted_marker_check

    cached = getattr(ctx, "_last_staged_marker_scan", None)
    post_tree = str((post_fingerprint.get("binding") or {}).get("tree_sha") or "")
    if (
        getattr(managed_assisted_marker_check, "__module__", "") == "supervisor.update_candidate"
        and isinstance(cached, tuple) and len(cached) == 3
        and cached[0] == str(pathlib.Path(ctx.repo_dir).resolve())
        and post_tree and cached[1] == post_tree and cached[2] is not None
    ):
        bad = cached[2]
        if not bad:
            return True, ""
        return False, (
            "⚠️ MANAGED_UPDATE_ERROR: unresolved conflict markers remain in: "
            + ", ".join(bad[:20])
            + " — remove every <<<<<<< / ======= / >>>>>>> before committing."
        )
    return managed_assisted_marker_check()
