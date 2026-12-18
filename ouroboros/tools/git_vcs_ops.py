"""Generic VCS inspection and rollback operations.

The ``ouroboros/tools/git.py`` facade re-exports these definitions. Shared
helpers are read through the call-time handle ``_git()`` so the facade binding
stays the one tests monkeypatch. ``_sanitize_git_error`` and
``format_protected_paths`` bind their owners at import time, including calls
from f-strings.
"""

from __future__ import annotations

import json
import pathlib
import posixpath
import subprocess
from typing import List, Optional

from ouroboros.git_observation import numstat_paths
from ouroboros.runtime_mode_policy import format_protected_paths
from ouroboros.tools.registry import ToolContext
from ouroboros.tool_access import ResolvedResourceBinding
from ouroboros.tools.git_plumbing import _sanitize_git_error
from ouroboros.tools.git_plumbing import _publish_git_error
from ouroboros.tools.tool_result import ToolResult, LegacyTextResultAdapter, _publish_tool_result, _replace_tool_result


def _git():
    """The parent module, read at call time.

    The parent owns the rebindable module state and the members tests
    monkeypatch there; reading them through the module at each call keeps
    one binding, where a from-import would freeze the value this leaf saw
    at import time.
    """
    from ouroboros.tools import git

    return git


def _limit_git_output(text: str, max_chars: int = 0) -> str:
    limit = int(max_chars or 0)
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit] + f"\n⚠️ OUTPUT_TRUNCATED: git output limited to {limit} characters by max_chars. Narrow with path, or ref/max_count for history."


def _vcs_binding(
    ctx: ToolContext,
    binding: Optional[ResolvedResourceBinding],
    *,
    root: str = "system_repo",
    path: str = ".",
) -> ResolvedResourceBinding:
    """Return the dispatch binding, with a system-repo fallback for direct callers.

    Public Tool API calls always receive a registry-built binding. The fallback
    preserves the historical system-repo target for internal/direct helper calls
    without making handler-local target selection part of the public contract.
    """

    resolved = binding or _git().build_resolved_resource_binding(
        ctx,
        root=root,
        operation="vcs",
        path=path or ".",
    )
    if resolved.operation != "vcs" or resolved.root not in {"active_workspace", "system_repo"}:
        raise ValueError(
            "generic VCS tools require a vcs binding on active_workspace or system_repo"
        )
    return resolved


def _vcs_result(text: str, binding: ResolvedResourceBinding, *, preserve_text: bool = False) -> str:
    receipt = f"VCS target: root={binding.root}; repo={binding.repository_path or binding.base_path}"
    rendered = str(text or "") if preserve_text else str(text or "").rstrip()
    if preserve_text:
        return f"{rendered}\n\n{receipt}"
    return f"{rendered}\n\n{receipt}" if rendered else receipt


def _vcs_validation_refusal(ctx: ToolContext, text: str) -> str:
    """Only explicit argument checks before Git dispatch own no-effect proof."""
    result = LegacyTextResultAdapter.from_text("vcs", text)
    return _publish_tool_result(ctx, _replace_tool_result(
        result, meta_updates={"operation_outcome": "completed_no_effect"}))


def _binding_relative_path(ctx: ToolContext, binding: ResolvedResourceBinding, requested: str) -> str:
    from ouroboros.tools.vcs_read import _literal_path

    return _literal_path(ctx, binding, requested, worktree_spelling=True)


def _git_status(
    ctx: ToolContext,
    path: str = "",
    max_chars: int = 0,
    root: str = "system_repo",
    _resolved_binding: Optional[ResolvedResourceBinding] = None,
) -> str:
    try:
        binding = _git()._vcs_binding(ctx, _resolved_binding, root=root, path=path or ".")
        cmd = ["git", "status", "--porcelain"]
        if relative := _git()._binding_relative_path(ctx, binding, path):
            cmd.extend(["--", relative])  # an ordinary pathspec, as before: globs keep working
        output = _git().run_cmd(cmd, cwd=binding.repository_path or binding.base_path)
        return _git()._vcs_result(
            _git()._limit_git_output(output, max_chars),
            binding,
        )
    except Exception as e:
        return _publish_git_error(
            ctx,
            f"⚠️ GIT_ERROR: {_sanitize_git_error(str(e))}",
        )


def _git_diff(
    ctx: ToolContext,
    staged: bool = False,
    path: str = "",
    stat: bool = False,
    name_only: bool = False,
    max_chars: int = 0,
    root: str = "system_repo",
    _resolved_binding: Optional[ResolvedResourceBinding] = None,
    **kwargs,
) -> str:
    try:
        binding = _git()._vcs_binding(ctx, _resolved_binding, root=root, path=path or ".")
        repo_dir = binding.repository_path or binding.base_path
        base, head = str(kwargs.get("base") or ""), str(kwargs.get("head") or "")
        if head and (not base or staged):
            return _publish_tool_result(ctx, ToolResult(status="error", code="TOOL_ARG_ERROR",
                text="⚠️ TOOL_ARG_ERROR (vcs_read diff): head requires base and cannot be combined with staged=true.",
                meta={"operation_outcome": "completed_no_effect"}))
        comparison = {}
        revisions = []
        for name, ref in (("base", base), ("head", head)):
            if ref:
                tree = _git().run_cmd(["git", "rev-parse", "--verify", "--end-of-options", f"{ref}^{{tree}}"], cwd=repo_dir).strip()
                revisions.append(tree)
                comparison.update({f"{name}_ref": ref, f"{name}_tree": tree})
        cmd = ["git", "diff"]
        if staged:
            cmd.append("--staged")
        if name_only:
            # With index refresh disabled, name-only can mistake stat dirt for edits.
            cmd.extend(["--numstat", "-z"])
        elif stat:
            cmd.append("--stat")
        cmd.extend(revisions)
        if relative := _git()._binding_relative_path(ctx, binding, path):
            cmd.extend(["--", relative])
        if not (stat or name_only):
            from ouroboros.tools.vcs_read import _protected_content_reason

            # A pathspec pattern can reach protected files its literal target does not name.
            scope = "" if any(ch in relative for ch in "*?[") else relative
            if reason := _protected_content_reason(ctx, binding, scope, "show"):
                return _git()._vcs_result(reason, binding)
        from ouroboros.protected_artifacts import shell_block_reason as protected_artifact_shell_block_reason

        protected_block = protected_artifact_shell_block_reason(
            ctx, cmd, cwd=str(repo_dir), default_cwd=repo_dir, binding=binding,
        )
        if protected_block:
            return _git()._vcs_result(protected_block, binding)
        output = _git().run_cmd(cmd, cwd=repo_dir)
        if name_only:
            paths = numstat_paths(output, cmd, lambda args: _git().run_cmd(args, cwd=repo_dir))
            output = "\n".join(json.dumps(path, ensure_ascii=False)
                               if any(ord(c) < 32 or c in '\\"' for c in path) else path for path in paths)
        text = _git()._vcs_result(_git()._limit_git_output(output, max_chars), binding)
        if comparison:
            comparison["kind"] = "tree_to_tree" if head else "tree_to_index" if staged else "tree_to_worktree"
            text += "\nComparison: " + json.dumps(comparison, ensure_ascii=False, sort_keys=True)
            return _publish_tool_result(ctx, ToolResult(status="ok", code="OK", text=text, meta={"comparison": comparison}))
        return text
    except Exception as e:
        return _publish_git_error(
            ctx,
            f"⚠️ GIT_ERROR: {_sanitize_git_error(str(e))}",
        )


def _ff_pull(repo_dir: pathlib.Path) -> str:
    try:
        branch = _git().run_cmd(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_dir,
        ).strip()
    except Exception as e:
        return f"⚠️ PULL_ERROR: Could not determine current branch: {e}"
    if not branch or branch == "HEAD":
        return "⚠️ PULL_ERROR: Not on a named branch (detached HEAD). Cannot pull."
    try:
        _git()._run_git_network_cmd(["git", "fetch", "origin"], cwd=repo_dir)
    except Exception as e:
        return f"⚠️ PULL_ERROR: git fetch failed: {_sanitize_git_error(str(e))}"
    try:
        before_sha = _git().run_cmd(["git", "rev-parse", "HEAD"], cwd=repo_dir).strip()
        remote_sha = _git().run_cmd(
            ["git", "rev-parse", f"origin/{branch}"], cwd=repo_dir,
        ).strip()
    except Exception as e:
        return f"⚠️ PULL_ERROR: Could not resolve SHAs: {e}"
    if before_sha == remote_sha:
        return f"Already up to date. HEAD={before_sha[:8]} matches origin/{branch}."
    try:
        new_commits = _git().run_cmd(
            ["git", "log", "--oneline", f"HEAD..origin/{branch}"], cwd=repo_dir,
        ).strip()
    except Exception:
        new_commits = "(could not list commits)"
    try:
        _git().run_cmd(["git", "merge", "--ff-only", f"origin/{branch}"], cwd=repo_dir)
    except Exception as e:
        err = str(e).strip()
        if "Not possible to fast-forward" in err or "diverged" in err.lower():
            return (
                f"⚠️ PULL_ERROR: Branches have diverged — cannot fast-forward.\n"
                f"Local HEAD: {before_sha[:8]}, origin/{branch}: {remote_sha[:8]}\n"
                "Manual resolution needed."
            )
        return f"⚠️ PULL_ERROR: git merge --ff-only failed: {_sanitize_git_error(err)}"
    try:
        after_sha = _git().run_cmd(["git", "rev-parse", "HEAD"], cwd=repo_dir).strip()
    except Exception:
        after_sha = remote_sha
    lines = [
        f"Pulled origin/{branch}: {before_sha[:8]} → {after_sha[:8]}",
        "", "New commits:",
    ]
    for line in (new_commits or "(none)").splitlines():
        lines.append(f"  {line}")
    return "\n".join(lines)


def _pull_from_remote(
    ctx: ToolContext,
    root: str = "system_repo",
    _resolved_binding: Optional[ResolvedResourceBinding] = None,
) -> str:
    try:
        binding = _git()._vcs_binding(ctx, _resolved_binding, root=root)
        return _git()._vcs_result(_git()._ff_pull(binding.base_path), binding)
    except Exception as e:
        return f"⚠️ PULL_ERROR: {_sanitize_git_error(str(e))}"


def _resolve_tracked_restore_specs(
    repo_dir: pathlib.Path,
    pathspecs: Optional[List[str]] = None,
) -> List[str]:
    """Return the caller pathspecs (or ``["."]`` when unscoped) that match HEAD or index.

    Preserves the caller's original pathspec semantics (instead of replaying
    expanded file names as recursive pathspecs), validates HEAD before any
    mutation, and uses ``"."`` for unscoped whole-repo restore so Git scans
    linearly. Returns ``[]`` when no HEAD/index entry matches (e.g., an
    untracked-only scope or an empty-tree HEAD).
    """
    from ouroboros.git_observation import host_git_env

    env = host_git_env()

    def _ls_files(specs: Optional[List[str]]) -> bytes:
        cmd = ["git", "ls-files", "--cached", "--with-tree=HEAD", "-z"]
        if specs:
            cmd.extend(["--", *specs])
        proc = subprocess.run(cmd, cwd=str(repo_dir), capture_output=True, timeout=60, env=env)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="replace").strip()
            raise RuntimeError(err or f"git ls-files failed (exit {proc.returncode})")
        return proc.stdout

    raw = _ls_files(pathspecs)
    if not raw:
        return []
    if not pathspecs:
        return ["."]
    if len(pathspecs) == 1:
        return list(pathspecs)
    matched_paths = {p.decode("utf-8", errors="surrogateescape") for p in raw.split(b"\0") if p}
    restore_specs: List[str] = []
    for spec in pathspecs:
        if (
            spec == "."
            or spec in matched_paths
            or any(p.startswith(spec + "/") for p in matched_paths)
            or bool(_ls_files([spec]))
        ):
            restore_specs.append(spec)
    return restore_specs


def _restore_tracked_specs(
    repo_dir: pathlib.Path,
    restore_specs: List[str],
) -> None:
    """Restore *restore_specs* in both index and worktree to match HEAD."""
    from ouroboros.git_observation import host_git_env

    if not restore_specs:
        return
    restore_proc = subprocess.run(
        ["git", "restore", "--source=HEAD", "--staged", "--worktree", "--", *restore_specs],
        cwd=str(repo_dir),
        capture_output=True,
        timeout=120,
        env=host_git_env(),
    )
    if restore_proc.returncode != 0:
        err = (restore_proc.stderr or restore_proc.stdout or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(err or f"git restore failed (exit {restore_proc.returncode})")


def _surviving_untracked_gitlinks(
    repo_dir: pathlib.Path,
    candidate_gitlinks: List[str],
) -> List[str]:
    """Return paths from *candidate_gitlinks* that left the index and still exist on disk."""
    from ouroboros.git_observation import host_git_env

    existing = [p for p in candidate_gitlinks if (repo_dir / p).exists()]
    if not existing:
        return []
    proc = subprocess.run(
        ["git", "ls-files", "--cached", "-z", "--", *existing],
        cwd=str(repo_dir),
        capture_output=True,
        timeout=60,
        env=host_git_env(),
    )
    if proc.returncode != 0:
        return [p.rstrip("/") + "/" for p in existing]
    still_indexed = {p.decode("utf-8", errors="surrogateescape") for p in proc.stdout.split(b"\0") if p}
    return [p.rstrip("/") + "/" for p in existing if p not in still_indexed]


def _porcelain_preview(
    repo_dir: pathlib.Path,
    pathspecs: Optional[List[str]] = None,
) -> List[str]:
    """Return byte-safe C-quoted two-column porcelain lines (staged + worktree + untracked)."""
    from ouroboros.git_observation import host_git_env

    cmd = ["git", "-c", "core.quotePath=true", "status", "--porcelain=v1", "--untracked-files=all"]
    if pathspecs:
        cmd.extend(["--", *pathspecs])
    proc = subprocess.run(cmd, cwd=str(repo_dir), capture_output=True, timeout=60, env=host_git_env())
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(err or f"git status failed (exit {proc.returncode})")
    decoded = proc.stdout.decode("utf-8", errors="backslashreplace")
    return [line for line in decoded.splitlines() if line]


def _restore_to_head(ctx: ToolContext, confirm: bool = False,
                     paths: Optional[List[str]] = None,
                     root: str = "system_repo",
                     _resolved_binding: Optional[ResolvedResourceBinding] = None) -> str:
    try:
        binding = _git()._vcs_binding(ctx, _resolved_binding, root=root)
    except Exception as e:
        return f"⚠️ RESTORE_ERROR: {_sanitize_git_error(str(e))}"
    # Resolve each requested path to the SETTLED form git itself will act on, and
    # let both the protected-path gate below and the checkout/clean action consume
    # that identical value. A divergent normalizer was a protected-path bypass:
    # the gate used normalize_repo_path() while the action used lstrip("./"),
    # which strips leading '.' AND '/' characters, so `../ouroboros/safety.py`
    # was judged as a different (unprotected) string and then checked out against
    # the real protected file. Collapsing is the load-bearing half: git resolves
    # `..` inside a pathspec, while normalize_repo_path() does not, so a gate fed
    # the uncollapsed string reads `tests/../ouroboros/safety.py` as unprotected
    # and the action still lands on `ouroboros/safety.py`. Judge and act on the
    # collapsed value, and refuse anything that leaves the repository root.
    normalized_paths: List[str] = []
    for _p in (paths or []):
        _raw = str(_p or "").strip()
        if not _raw:
            continue
        if _raw.startswith(":"):
            # Pathspec magic (":/", ":(glob)", ":!", ...) re-scopes or negates a
            # pathspec behind the gate's back; a plain repo-relative path never
            # needs it, so refuse rather than judge a string git reads differently.
            return _vcs_validation_refusal(ctx, _git()._vcs_result(
                f"⚠️ RESTORE_ERROR: pathspec magic is not supported: {_raw}", binding,
            ))
        _collapsed = posixpath.normpath(_git().normalize_repo_path(_raw))
        if posixpath.isabs(_collapsed) or _collapsed == ".." or _collapsed.startswith("../"):
            return _vcs_validation_refusal(ctx, _git()._vcs_result(
                f"⚠️ RESTORE_ERROR: path escapes the repository root: {_raw}", binding,
            ))
        normalized_paths.append(_collapsed)
    if paths and not normalized_paths:
        return _vcs_validation_refusal(ctx, _git()._vcs_result("⚠️ RESTORE_ERROR: No valid paths provided.", binding))
    repo_dir = binding.base_path
    targets_system = _git().binding_targets_system_repo(ctx, binding)
    if normalized_paths and targets_system:
        # Judge exact protected pathspecs immediately, before scanning status.
        for norm in normalized_paths:
            if _git().is_protected_runtime_path(norm):
                return _git()._vcs_result(
                    f"⚠️ RESTORE_BLOCKED: Cannot restore protected file: {norm}. "
                    "Protected core/contract/release paths must be changed through reviewed commits.",
                    binding,
                )
    try:
        # NUL-delimited porcelain via the shared review helper: run_cmd() strips
        # its stdout, and a worktree-only modification renders as " M path", so
        # the stripped first line lost its leading space and the column-based
        # line parser dropped the first CHARACTER of that path — the protected
        # gate then judged "IBLE.md" while the restore acted on BIBLE.md.
        # Scope directly to normalized_paths when provided (avoiding an
        # unnecessary whole-checkout scan on single-file restores).
        from ouroboros.tools.review_helpers import list_changed_paths_from_git_status

        dirty_files = list_changed_paths_from_git_status(
            pathlib.Path(repo_dir),
            normalized_paths or None,
            include_sources_for_renames=True,
        )
    except Exception as e:
        return _git()._vcs_result(f"⚠️ RESTORE_ERROR: git status failed: {e}", binding)
    if not dirty_files:
        if normalized_paths:
            return _git()._vcs_result(
                "Nothing to restore — selected path(s) have no uncommitted changes.",
                binding,
            )
        return _git()._vcs_result("Nothing to restore — working directory is already clean.", binding)
    if targets_system:
        if normalized_paths:
            # A pathspec is not a path: git expands directories, fnmatch wildcards,
            # and "." to a FILE SET. Judge the resolved damage set from the SAME
            # pathspecs the restore and clean steps below consume.
            damage_protected = sorted({
                f for f in dirty_files if f and _git().is_protected_runtime_path(f)
            })
            if damage_protected:
                return _git()._vcs_result(
                    f"⚠️ RESTORE_BLOCKED: pathspec matches protected file(s) with uncommitted "
                    f"changes: {format_protected_paths(damage_protected)}. "
                    "Protected core/contract/release paths must be changed through reviewed commits.",
                    binding,
                )
        else:
            affected_protected = _git().protected_paths_in(dirty_files)
            if affected_protected:
                return _git()._vcs_result(
                    f"⚠️ RESTORE_BLOCKED: Uncommitted changes touch protected file(s): "
                    f"{format_protected_paths(affected_protected)}. "
                    f"Use paths= to restore specific non-critical files, or resolve manually.",
                    binding,
                )
    if not confirm:
        try:
            status_lines = _porcelain_preview(pathlib.Path(repo_dir), normalized_paths or None)
        except Exception as e:
            return _git()._vcs_result(
                f"⚠️ RESTORE_ERROR: preview unavailable: {_sanitize_git_error(str(e))}",
                binding,
            )
        if not status_lines:
            return _git()._vcs_result(
                "⚠️ RESTORE_ERROR: preview unavailable (git status returned no entries for dirty scope).",
                binding,
            )
        preview = ["Uncommitted changes that will be lost (staged/worktree status):", ""]
        limit = 50
        for line in status_lines[:limit]:
            preview.append(f"  {line}")
        if len(status_lines) > limit:
            preview.append(
                f"  ... ({len(status_lines) - limit} more path(s) omitted; narrow with paths=)"
            )
        preview.append("")
        preview.append("Call again with confirm=true to proceed.")
        return _git()._vcs_result("\n".join(preview), binding)
    # Reuse the exact contained, normalized paths the gate above judged.
    repo_path = pathlib.Path(repo_dir)
    scope_paths = normalized_paths or None
    # Validate HEAD and resolve matching tracked/staged pathspecs BEFORE any
    # filesystem mutation (so an unborn HEAD fails cleanly without deleting files).
    try:
        restore_specs = _resolve_tracked_restore_specs(repo_path, scope_paths)
    except Exception as e:
        return _git()._vcs_result(
            f"⚠️ RESTORE_ERROR: git restore failed: {_sanitize_git_error(str(e))}",
            binding,
        )
    # Record any staged gitlink checkouts in scope before restore removes them
    # from the index (where exact-path `git clean -fd` skips them silently).
    candidate_gitlinks = [
        p for p in dirty_files
        if p and not p.endswith("/") and (repo_path / p / ".git").exists()
    ]
    # Clean untracked files BEFORE restoring tracked/staged files so cleanup
    # runs under the exact .gitignore rules observed by the protection gate and
    # preview (e.g., removing a staged .gitignore cannot expose previously
    # ignored files to deletion).
    clean_cmd = ["git", "clean", "-fd", "--", *normalized_paths] if normalized_paths else ["git", "clean", "-fd"]
    try:
        clean_out = _git().run_cmd(clean_cmd, cwd=repo_dir)
    except Exception as e:
        return _git()._vcs_result(
            f"⚠️ RESTORE_ERROR: git clean failed: {_sanitize_git_error(str(e))}",
            binding,
        )
    if restore_specs:
        try:
            _restore_tracked_specs(repo_path, restore_specs)
        except Exception as e:
            detail = _sanitize_git_error(str(e))
            removed_untracked = any(
                line.startswith("Removing ")
                for line in str(clean_out or "").splitlines()
            )
            if removed_untracked:
                return _git()._vcs_result(
                    f"⚠️ RESTORE_PARTIAL: untracked files removed by `git clean`, "
                    f"but `git restore` failed and tracked/staged changes may remain: {detail}",
                    binding,
                )
            return _git()._vcs_result(f"⚠️ RESTORE_ERROR: git restore failed: {detail}", binding)
    # Git's single-`-f` clean deliberately preserves untracked nested Git
    # repositories while exiting 0 (and may print nothing when the nested repo
    # itself is the pathspec). Also catch staged-new gitlinks whose index entry
    # was removed by `git restore`, leaving the populated nested checkout on disk.
    skipped_nested = sorted({
        *(
            p for p in dirty_files
            if p.endswith("/") and (repo_path / p).exists()
        ),
        *(
            line[len("Skipping repository "):].strip().rstrip("/") + "/"
            for line in str(clean_out or "").splitlines()
            if line.startswith("Skipping repository ")
        ),
        *(_surviving_untracked_gitlinks(repo_path, candidate_gitlinks) if restore_specs else []),
    })
    if skipped_nested:
        listed = ", ".join(skipped_nested)
        return _git()._vcs_result(
            f"⚠️ RESTORE_PARTIAL: preserved untracked nested Git repository path(s) "
            f"not removed by `git clean -fd`: {listed}. Clean or remove them explicitly if intended.",
            binding,
        )
    if normalized_paths:
        return _git()._vcs_result(f"Restored {len(normalized_paths)} path(s) to HEAD.", binding)
    return _git()._vcs_result(
        "All uncommitted changes discarded. Working directory matches HEAD.",
        binding,
    )


def _revert_commit(
    ctx: ToolContext,
    sha: str,
    confirm: bool = False,
    root: str = "system_repo",
    _resolved_binding: Optional[ResolvedResourceBinding] = None,
) -> str:
    try:
        binding = _git()._vcs_binding(ctx, _resolved_binding, root=root)
    except Exception as e:
        return f"⚠️ REVERT_ERROR: {_sanitize_git_error(str(e))}"
    repo_dir = binding.base_path
    sha = sha.strip()
    if not sha:
        return _vcs_validation_refusal(ctx, _git()._vcs_result("⚠️ REVERT_ERROR: sha parameter is required.", binding))
    try:
        full_sha = _git().run_cmd(
            ["git", "rev-parse", "--verify", sha], cwd=repo_dir,
        ).strip()
    except Exception:
        return _git()._vcs_result(f"⚠️ REVERT_ERROR: Commit '{sha}' not found.", binding)
    try:
        parents = _git().run_cmd(
            ["git", "rev-list", "--parents", "-1", full_sha], cwd=repo_dir,
        ).strip().split()
    except Exception:
        parents = [full_sha]
    if len(parents) > 2:
        return _git()._vcs_result(
            f"⚠️ REVERT_ERROR: Commit {sha[:8]} is a merge commit ({len(parents)-1} parents). "
            "git revert on merge commits requires specifying a parent.",
            binding,
        )
    try:
        changed_files = _git().run_cmd(
            ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", full_sha],
            cwd=repo_dir,
        ).strip().splitlines()
    except Exception:
        changed_files = []
    protected_changes = (
        _git().protected_paths_in(changed_files)
        if _git().binding_targets_system_repo(ctx, binding)
        else []
    )
    from ouroboros.consciousness_authority import effective_runtime_mode
    from ouroboros.runtime_mode_policy import mode_allows_protected_write

    mode = effective_runtime_mode(_git()._current_runtime_mode(), getattr(ctx, "task_metadata", None))
    if protected_changes and not (mode_allows_protected_write(mode) or _git()._authorized_managed_update_resolver(ctx)):
        return _git()._vcs_result(
            f"⚠️ CORE_PROTECTION_BLOCKED: Runtime mode {mode} cannot revert protected file(s): "
            f"{format_protected_paths(protected_changes)}. "
            "Mechanical revert is review-exempt, but retains the caller's runtime-mode authority.",
            binding,
        )
    try:
        commit_msg = _git().run_cmd(
            ["git", "log", "-1", "--format=%s", full_sha], cwd=repo_dir,
        ).strip()
    except Exception:
        commit_msg = "(unknown)"
    if not confirm:
        try:
            diff_stat = _git().run_cmd(
                ["git", "diff", f"{full_sha}^..{full_sha}", "--stat"], cwd=repo_dir,
            ).strip()
        except Exception:
            diff_stat = "(could not generate diff)"
        return _git()._vcs_result(
            f"This will revert commit {full_sha[:8]}:\n"
            f"  Message: {commit_msg}\n"
            f"  Files changed:\n{diff_stat}\n\n"
            "A new commit will be created that undoes these changes.\n"
            "Call again with confirm=true to proceed.",
            binding,
        )
    try:
        status = _git().run_cmd(["git", "status", "--porcelain"], cwd=repo_dir).strip()
    except Exception:
        status = ""
    if status:
        return _git()._vcs_result(
            "⚠️ REVERT_ERROR: Working directory is not clean.\n"
            "Commit or discard changes first (use vcs_restore), then retry.",
            binding,
        )
    lock = _git()._acquire_git_lock(ctx)
    try:
        try:
            _git().run_cmd(["git", "revert", "--no-edit", full_sha], cwd=repo_dir)
        except Exception as e:
            try:
                _git().run_cmd(["git", "revert", "--abort"], cwd=repo_dir)
            except Exception:
                pass
            return _git()._vcs_result(f"⚠️ REVERT_ERROR: git revert failed: {e}", binding)
    finally:
        _git()._release_git_lock(lock)
    return _git()._vcs_result(
        f"Reverted commit {full_sha[:8]}: {commit_msg}\nNew revert commit created.",
        binding,
    )
