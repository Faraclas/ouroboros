"""The one writer of patch apply/reject verdicts (artifact + custody row).

Extracted from ``tools/subagent_integration.py`` at its module-size ceiling:
one coherent WRITE concern shared by both patch pipelines
(``integrate_subagent_patch`` and ``integrate_delegated_patch``, which mints
``run_<rid>`` subjects). The subagent-integration module re-exports it, so
every historical import and monkeypatch target keeps working.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import pathlib
import subprocess
from typing import Any, Dict, Iterator, List

from ouroboros.artifacts import task_artifact_dir_path, task_id_for_artifacts
from ouroboros.tools.registry import ToolContext
from ouroboros.utils import atomic_write_json, utc_now_iso

log = logging.getLogger(__name__)


def retained_verdicts(canonical_root: Any, task_id: str, child_task_id: str) -> Iterator[Dict[str, Any]]:
    """Read TASK's retained verdict on CHILD from its host-layout artifact stores.

    Include collision copies named by their bytes at the publication owner.
    Missing is none; unreadable, linked or mismatched material raises. The existing
    custody lock keeps drive promotion/GC from moving a file between the reads.
    This reader only refuses a second decision; it never attests that a row landed.
    """
    from ouroboros.task_custody import _collision, task_artifact_stores, task_custody_lock

    with task_custody_lock(canonical_root, task_id) as locked:
        if not locked:
            raise OSError(f"{task_id}'s retained decision stores are busy")
        for store in task_artifact_stores(canonical_root, task_id):
            path = store / f"subagent_patch_verdict_{child_task_id}.json"
            if store.resolve(strict=False) != store:
                raise ValueError(f"{store} is not an own artifact store")
            # Publication retains changed bytes at _collision(path, sha256(bytes)).
            # A dotted child's own verdict also shares this prefix, but is not a
            # collision copy. Do not read that unrelated decision as this child's.
            variants = [path, *store.glob(f"{path.stem}.*{path.suffix}")]
            for variant in variants:
                if variant.is_symlink():
                    raise ValueError(f"{variant} is not an own artifact-store file")
                try:
                    data = variant.read_bytes()
                except FileNotFoundError:
                    continue
                if variant != path and _collision(path, hashlib.sha256(data).hexdigest()) != variant:
                    continue
                verdict = json.loads(data.decode("utf-8"))
                if not (isinstance(verdict, dict) and verdict.get("parent_task_id") == task_id
                        and verdict.get("child_task_id") == child_task_id):
                    raise ValueError(f"{variant} is not {task_id}'s verdict on {child_task_id}")
                yield verdict


def index_entries(target: pathlib.Path, paths: List[str]) -> Dict[str, tuple]:
    """Each of PATHS the target's index holds: every stage as ``ls-files --stage`` prints it (and ``update-index
    --index-info`` takes back), then the flags Git keeps beside it, ``+assume-unchanged``, ``+skip-worktree``
    and ``+intent-to-add``. Raises when the index cannot be read: unknown is not untracked."""
    wanted, entries, flags, listed, ita = set(paths), {}, {}, b"", b""
    # Only PATHS are listed, as literal pathspecs (the exact match below drops a directory's other entries),
    # in argv batches well under Windows' command-line limit: never a whole-index inventory.
    batch: List[str] = []
    for path in [*sorted(wanted), None]:
        if batch and (path is None or sum(len(item) + 1 for item in batch) + len(path) > 16000):
            listed += subprocess.run(
                ["git", "--literal-pathspecs", "ls-files", "--stage", "-v", "-z", "--", *batch],
                cwd=str(target), capture_output=True, check=True,
            ).stdout
            ita += subprocess.run(
                ["git", "--literal-pathspecs", "diff-files", "--diff-filter=A", "--name-only", "-z", "--", *batch],
                cwd=str(target), capture_output=True, check=True,
            ).stdout
            batch = []
        if path is not None:
            batch.append(path)
    for line in listed.split(b"\0"):
        meta, _, raw = line.partition(b"\t")
        if (path := raw.decode("utf-8", errors="surrogateescape")) in wanted:
            tag, _, entry = meta.decode("ascii").partition(" ")
            entries.setdefault(path, []).append(entry)
            if tag in ("h", "s"):
                flags.setdefault(path, set()).add("+assume-unchanged")
            if tag in ("S", "s"):
                flags.setdefault(path, set()).add("+skip-worktree")
    for raw in ita.split(b"\0"):
        if (path := raw.decode("utf-8", errors="surrogateescape")) in entries:
            flags.setdefault(path, set()).add("+intent-to-add")
    return {path: (*sorted(rows), *sorted(flags.get(path, ()))) for path, rows in entries.items()}


def staged_postimage(target: pathlib.Path, paths: List[str]) -> str:
    """One digest of what an apply left, read under the caller's repo lock: the target folder's and its
    ``.git``'s identity, HEAD (a commit, or a positively unborn branch of a new repository), each touched
    path's raw file side and its index entries (stages and flags). ``""`` when any part is unknown: no
    recovery proof, while the original apply's own outcome stands."""
    from ouroboros.workspace_file_outputs import _path, _side
    from ouroboros.workspace_preflight import git_head_basis

    try:
        if not paths:
            return ""
        identity = [(s.st_dev, s.st_ino) for s in map(os.lstat, (target, target / ".git"))]
        head, basis = git_head_basis(target)
        # The branch HEAD names, read here: an unborn branch has no commit to compare, so its ref is its identity.
        symref = subprocess.run(["git", "symbolic-ref", "--quiet", "HEAD"], cwd=str(target), capture_output=True)
        if basis not in {"known", "unborn"} or symref.returncode not in (0, 1) or (basis == "unborn" and symref.returncode):
            return ""
        ref = symref.stdout.decode("utf-8", errors="surrogateescape").strip() if symref.returncode == 0 else "(detached)"
        files = {path: _side(_path(target, path)) for path in paths}
        state = [identity, [basis, head, ref], files, index_entries(target, paths)]
        return hashlib.sha256(json.dumps(state, sort_keys=True).encode("ascii")).hexdigest()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return ""


def staging_receipt(count: int, unindexed: List[str]) -> tuple[str, str, str]:
    """Human-readable staging summary shared by applied and unwritten-disposition messages."""
    if not unindexed:
        return f"{count} file(s), staged", "", "Changes are staged but NOT committed"
    staged_count = max(0, count - len(unindexed))
    shown = ", ".join(unindexed[:8]) + (" …" if len(unindexed) > 8 else "")
    return (
        f"{count} file(s), {staged_count} staged, {len(unindexed)} unstaged",
        f" ({len(unindexed)} path(s) delivered unstaged: {shown}.)",
        "Staged changes are NOT committed",
    )


def git_apply_completion(drive: Any, entry) -> Dict[str, Any]:
    """The recorded successful staging observation of the run's exact pending apply attempt, read only from
    the marks of the task its durable apply intent names as author; ``{}`` when absent, unreadable or older.
    The caller still proves its own admission, the target and the observed state."""
    from ouroboros.delegate_custody_current import marks
    from ouroboros.store import StoreError

    author = str(getattr(entry, "patch_apply_by", "") or "")
    if not entry.patch_apply_key or not author:
        return {}
    try:
        rows = marks(drive, author).get("patch_verdicts", [])
    except (OSError, StoreError):
        return {}
    for row in reversed(rows):
        proof = row.get("git_apply_completion") or {}
        if (row.get("task_id") == author and row.get("child_task_id") == f"run_{entry.run_id}"
                and row.get("pipeline") == "delegated" and row.get("disposition") == "applied"
                and row.get("applied") is True and isinstance(proof, dict)
                and proof.get("apply_key") == entry.patch_apply_key
                and proof.get("invocation_id") == entry.invocation_id and isinstance(proof.get("reason"), str)
                and isinstance(proof.get("unindexed"), list)
                and all(len(str(proof.get(key) or "")) == 64 for key in ("manifest_sha256", "postimage_sha256"))):
            return row
    return {}


def write_patch_verdict(
    ctx: ToolContext,
    child_task_id: str,
    *,
    outcome: str,
    reason: str,
    files: List[str],
    manifest: Dict[str, Any],
    applied: bool,
    conflicts: List[str],
    protected: List[str],
    target: str = "",
    lineage: Dict[str, str] | None = None,
    observation: Dict[str, Any] | None = None,
    failures: List[str] | None = None,
) -> str:
    """``parent_task_id`` names the deciding task. An owner-Continue successor deciding
    its predecessor's child adds ``lineage``: the authority, the child's recorded parent
    and the exact result hash it judged. The child's own records are never rewritten."""
    parent_task_id = task_id_for_artifacts(ctx)
    verdict = {
        "schema_version": 1,
        "created_at": utc_now_iso(),
        "tool": "integrate_subagent_patch",
        "parent_task_id": parent_task_id,
        "child_task_id": child_task_id,
        "outcome": outcome,
        "applied": bool(applied),
        "reason": str(reason or ""),
        "target_root": str(target or ""),
        "files": list(files or []),
        "protected_matches": list(protected or []),
        "conflicts": list(conflicts or []),
        "patch_sha256": str((manifest or {}).get("sha256") or ""),
        "diffstat": str((manifest or {}).get("diffstat") or ""),
        **(observation or {}),
        **(lineage or {}),
    }
    observed = str(verdict.get("observed_outcome") or "")
    path = None
    artifact_write_failed = False
    try:  # preparing the folder is part of the optional file copy: its failure never skips the custody row
        art_dir = task_artifact_dir_path(getattr(ctx, "drive_root", "."), parent_task_id, create=True)
        path = art_dir / f"subagent_patch_verdict_{child_task_id}.json"
        atomic_write_json(path, verdict, trailing_newline=True)
    except Exception:
        artifact_write_failed = True
        if failures is not None:
            failures.append("verdict_artifact_write_failed")
    # D-trace: the apply/reject decision also lands as a typed row in the
    # custody event log, ONE replayable store for both patch pipelines (the
    # delegated pipeline's run-keyed PATCH_DISPOSED row rides beside it); the
    # decision gate replays it to refuse a second decision on the same result.
    # A failed artifact write is disclosed on the row rather than dying as a
    # silent "".
    custody_row_landed = False
    try:
        from ouroboros import delegate_custody as custody

        # The canonical (budget) custody root, like every other custody write —
        # a row on a child's drive_root cannot outlive a pruned child drive, and
        # the decision reader replays the canonical log.
        custody_row_landed = custody.emit(custody.custody_root(ctx), "delegate_run_patch_verdict", {
            "run_id": "",
            "task_id": parent_task_id,
            "child_task_id": child_task_id,
            # The delegated pipeline mints its verdict subject as run_<rid>
            # (every _integrate_delegated_patch call site); classifying at
            # the ONE writer keeps that convention local instead of leaking
            # prefix-matching into readers.
            "pipeline": "delegated" if child_task_id.startswith("run_") else "subagent",
            "disposition": outcome,
            "applied": bool(applied),
            "reason": str(reason or "")[:600],
            "patch_sha256": str(verdict.get("patch_sha256") or ""),
            "verdict_artifact_write_failed": artifact_write_failed,
            # Where the verdict was judged (a shared child folder need not be the
            # parent's); absent when no target is known, as on legacy rows.
            **({"target_root": verdict["target_root"]} if verdict["target_root"] else {}),
            **({"observed_outcome": observed} if observed else {}),
            **({"git_apply_completion": verdict["git_apply_completion"]} if verdict.get("git_apply_completion") else {}),
            **(lineage or {}),
        })
    except Exception:
        log.warning("subagent patch verdict custody row failed", exc_info=True)
    if not custody_row_landed:
        if failures is not None:
            failures.append("custody_row_write_failed")
        # `custody.emit` reports durable-append failure as a FALSE RETURN, not
        # an exception (delegate_custody's own contract) — and the custody row
        # is what the decision reader replays: without this, a lost row reads
        # as "nothing recorded" when an attestation was made. Disclose the miss
        # on the artifact (absence ≠ clean).
        if path is not None and not artifact_write_failed:
            try:
                verdict["custody_row_write_failed"] = True
                atomic_write_json(path, verdict, trailing_newline=True)
            except Exception:
                log.debug("subagent patch verdict custody-miss disclosure failed", exc_info=True)
    return "" if artifact_write_failed else str(path)
