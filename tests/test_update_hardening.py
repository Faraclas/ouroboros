"""Hardening round (codex code-review C1-C3): bounded update git plumbing,
the single-batch staged-marker scan, and the merge-write tests-evidence
record. Split out of ``test_update_merge_assisted.py`` at the module-size
gate; the repo fixtures are shared from that suite."""

import supervisor.git_ops as git_ops
import supervisor.update_merge as update_merge
from tests.test_update_merge_assisted import (
    _authority_metadata,
    _conflict_repo,
    _git,
    _init_repo,
    _materialized_conflict_tx,
    _point_at,
    _supervisor_events,
)

# ---------------------------------------------------------------------------
# Hardening round (C1-C3): bounded git plumbing, batched marker scan, and the
# merge-write tests-evidence record.
# ---------------------------------------------------------------------------


def test_git_run_is_bounded_and_reports_a_typed_timeout(tmp_path):
    """C1: the update plumbing runs while the UPDATE LOCK is held — a hung git
    (clean filter, merge driver, repo lock, blocked FS) must be killed and
    surface as the typed timeout rc, never wedge the flow forever."""
    import sys

    from supervisor import update_candidate

    rc, out, err = update_candidate._git_run(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=str(tmp_path), timeout=1.0,
    )
    assert rc == git_ops.FETCH_TIMEOUT_RC
    assert "timed out" in err
    assert out == ""


def test_marker_check_scans_all_staged_blobs_in_one_batch_process(tmp_path, monkeypatch):
    """C2: the staged-blob scan is ONE bounded ``git cat-file --batch`` process
    for the whole staged set (plus the one name scan) — never a subprocess per
    path — and still flags exactly the marker-carrying file."""
    repo, head = _init_repo(tmp_path)
    _point_at(monkeypatch, tmp_path, repo, head)
    for index in range(12):
        (repo / f"f{index}.txt").write_text(f"content {index}\n")
    (repo / "f3.txt").write_text("<<<<<<< ours\nx\n=======\ny\n>>>>>>> theirs\n")
    _git(repo, "add", "-A")

    calls = []
    real_runner = git_ops._run_git_process_bounded

    def _counting(cmd, **kwargs):
        calls.append(list(cmd))
        return real_runner(cmd, **kwargs)

    monkeypatch.setattr(git_ops, "_run_git_process_bounded", _counting)
    ok, err = update_merge.managed_assisted_marker_check()

    assert not ok and "f3.txt" in err
    assert len(calls) == 2, calls  # the -z name scan + ONE cat-file --batch
    assert calls[1][:3] == ["git", "cat-file", "--batch"]


def test_marker_check_unmerged_staged_entry_is_an_inspection_error(tmp_path, monkeypatch):
    """C2 parity pin: an UNMERGED index entry has no stage-0 blob — the batch
    resolves it to ``missing`` and the gate reports the same typed inspection
    error the per-path scan reported."""
    repo, head, plan = _conflict_repo(tmp_path, monkeypatch)
    ok_m, msg, _m0 = update_merge.materialize_assisted_merge_live(
        head, plan["local_snapshot"], plan["target_sha"], plan["base_sha"]
    )
    assert ok_m, msg
    # a.txt is unmerged and NOT git-added: no stage-0 entry to inspect.
    ok, err = update_merge.managed_assisted_marker_check()
    assert not ok and "could not inspect staged file a.txt" in err


def test_tests_evidence_write_preserves_a_concurrent_phase_transition(tmp_path, monkeypatch):
    """C3 (W2 class): a concurrent finalizer/commit-transition write landing
    between the evidence record's tx read and its write must SURVIVE — the
    evidence lands as a merge-write of only its own key, never a wholesale
    write-back of the stale snapshot."""
    from supervisor import update_candidate

    repo, head, plan, tx = _materialized_conflict_tx(tmp_path, monkeypatch)
    meta = _authority_metadata(tx)
    real_snapshot = update_candidate.worktree_snapshot_tree

    def _racing_snapshot(base_ref, **kwargs):
        current = update_merge.read_update_tx()
        current["phase"] = "committing_assisted"
        current["race_key"] = "concurrent-writer"
        update_merge.write_update_tx(current)
        return real_snapshot(base_ref, **kwargs)

    monkeypatch.setattr(update_candidate, "worktree_snapshot_tree", _racing_snapshot)
    tree = update_merge.record_managed_tests_evidence("resolver", meta)

    assert tree
    durable = update_merge.read_update_tx()
    assert durable["phase"] == "committing_assisted"  # the concurrent write survived
    assert durable["race_key"] == "concurrent-writer"
    assert (durable.get("tests_evidence") or {}).get("tree") == tree


def test_tests_evidence_on_corrupt_marker_skips_loudly_and_keeps_the_tree(tmp_path, monkeypatch):
    """C3 corrupt branch (F1 semantics): a marker corrupted between the read
    and the write is NEVER overwritten by the forensic evidence — the write is
    skipped with a loud supervisor row and the caller still gets the tree for
    the process-held proof."""
    from supervisor import update_candidate

    repo, head, plan, tx = _materialized_conflict_tx(tmp_path, monkeypatch)
    meta = _authority_metadata(tx)
    marker_path = update_merge._update_tx_marker_path()
    real_snapshot = update_candidate.worktree_snapshot_tree

    def _corrupting_snapshot(base_ref, **kwargs):
        marker_path.write_text("{corrupt", encoding="utf-8")
        return real_snapshot(base_ref, **kwargs)

    monkeypatch.setattr(update_candidate, "worktree_snapshot_tree", _corrupting_snapshot)
    tree = update_merge.record_managed_tests_evidence("resolver", meta)

    assert tree  # the process-held proof still gets its tree
    assert marker_path.read_text(encoding="utf-8") == "{corrupt"  # evidence preserved
    skipped = _supervisor_events(tmp_path, "managed_update_tx_phase_write_skipped_corrupt")
    assert skipped and "tests_evidence" in skipped[-1]["patch_keys"]


def test_marker_check_handles_non_utf8_filenames(tmp_path, monkeypatch):
    """N1 (re-gate): a valid POSIX filename with non-UTF-8 bytes must ride the
    batch as RAW BYTES end-to-end — fsdecode surrogates re-encoded strict-UTF-8
    previously raised an uncaught UnicodeEncodeError. The marker-carrying file
    is still flagged, weird name and all."""
    import os

    repo, head = _init_repo(tmp_path)
    _point_at(monkeypatch, tmp_path, repo, head)
    raw_name = b"bad-\xff.txt"
    try:
        with open(os.path.join(os.fsencode(str(repo)), raw_name), "wb") as fh:
            fh.write(b"<<<<<<< ours\nx\n=======\ny\n>>>>>>> theirs\n")
    except (OSError, ValueError):
        import pytest as _pytest

        _pytest.skip("filesystem refuses non-UTF-8 filenames")
    (repo / "clean.txt").write_text("fine\n")
    _git(repo, "add", "-A")

    ok, err = update_merge.managed_assisted_marker_check()

    assert not ok
    assert "conflict markers" in err and "bad-" in err


def test_render_prompt_diff_caches_non_default_widths(tmp_path, monkeypatch):
    """C5 tail (re-gate): the -U0 fit rung re-renders per consumer — the body
    for a non-default width must be computed ONCE per (subject, width) and
    served from the subject's own render cache afterwards (the subject itself
    is ctx-memoized per attempt, so the cache inherits that invalidation)."""
    import ouroboros.tools.review_subject as review_subject_mod
    from ouroboros.tools.review_subject import managed_review_subject as _build

    from tests.test_managed_review_subject import _managed_resolution_repo

    repo, ctx, tx = _managed_resolution_repo(tmp_path, monkeypatch)
    subject = _build(ctx, repo)
    assert subject is not None

    calls = {"count": 0}
    real_delta = review_subject_mod._tree_delta_diff

    def _counting(*args, **kwargs):
        calls["count"] += 1
        return real_delta(*args, **kwargs)

    monkeypatch.setattr(review_subject_mod, "_tree_delta_diff", _counting)

    first = subject.render_prompt_diff(unified=0)
    second = subject.render_prompt_diff(unified=0)
    assert first == second
    assert calls["count"] == 1  # one subprocess for two -U0 renders
    # The default width never re-runs git at all (the built body is reused).
    subject.render_prompt_diff()
    assert calls["count"] == 1


def test_managed_resolver_cyber_pro_orphan_marker_and_non_cyber_refusal(tmp_path, monkeypatch):
    import json
    from ouroboros import commit_admission
    from ouroboros.review_ledger import CouplingOutcome
    from ouroboros.tools import git as owner, review_helpers
    from ouroboros.tools.registry import ToolContext

    repo, head = _init_repo(tmp_path)
    (repo / "VERSION").write_text("1.0.0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add VERSION")
    _git(repo, "checkout", "-q", "-b", "remote-sim")
    (repo / "a.txt").write_text("remote change\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "remote edits a")
    _git(repo, "checkout", "-q", head)
    (repo / "a.txt").write_text("local change\n")
    _point_at(monkeypatch, tmp_path, repo, head)
    plan = update_merge.plan_managed_update_merge(fetch=False)
    ok, msg, m0 = update_merge.materialize_assisted_merge_live(
        head, plan["local_snapshot"], plan["target_sha"], plan["base_sha"],
    )
    assert ok, msg
    tx = {
        "phase": "assisted_resolution", "task_id": "resolver",
        "pre_update_sha": plan["base_sha"], "pre_update_branch": head,
        "local_snapshot": plan["local_snapshot"], "target_sha": plan["target_sha"],
    }
    update_merge.write_update_tx(tx)
    meta = _authority_metadata(tx)
    ctx = ToolContext(
        repo_dir=repo, drive_root=tmp_path / "data", system_repo_dir=repo,
        task_id="resolver", task_metadata=meta, emit_progress_fn=lambda *a: None,
    )
    monkeypatch.setattr(review_helpers, "check_worktree_readiness", lambda *a, **kw: [])
    monkeypatch.setattr(commit_admission, "release_metadata_diagnostics", lambda *a, **kw: {
        "source": "index", "status": "not_applicable", "findings": [], "unavailable": []})
    monkeypatch.setattr(owner, "_auto_push", lambda *a, **kw: "")
    tests_ran = []
    monkeypatch.setattr(owner, "_run_review_preflight_tests", lambda *a, **kw: tests_ran.append(True) or None)
    monkeypatch.setattr(owner, "_managed_post_commit_tests_gate", lambda *a, **kw: "")
    monkeypatch.setattr(owner, "_finish_managed_commit", lambda *a, **kw: "OK: managed committed")

    def reviewer(_c, _m, **kw):
        from ouroboros.review_dispatch import invoke_review_paid_stamp
        invoke_review_paid_stamp(ctx._review_paid_stamp)
        ctx._last_triad_raw_results = [{"slot_id": "critic", "status": "responded", "parsed": [], "raw_text": "[]"}]
        return None, CouplingOutcome(verdict="PASS", status="responded"), "", []

    monkeypatch.setattr(owner, "_run_parallel_review", reviewer)
    (repo / "notes.md").write_text("clean\n>>>>>>> theirs\n")
    (repo / "a.txt").write_text("resolved\n")

    # Outside Cyber Pro: orphan marker refuses before review/commit.
    monkeypatch.setenv("OUROBOROS_RUNTIME_MODE", "pro")
    monkeypatch.setenv("OUROBOROS_REVIEW_ENFORCEMENT", "blocking")
    refused = owner._repo_commit_push(ctx, "Managed merge", skip_advisory_review=True)
    assert "PREFLIGHT_BLOCKED" in refused and "notes.md" in refused
    assert not tests_ran

    # In Cyber Pro: orphan marker warns before Git, mandatory tests STILL run, and continuation commits 2-parent merge.
    monkeypatch.setenv("OUROBOROS_RUNTIME_MODE", "cyber_pro")
    monkeypatch.setenv("OUROBOROS_REVIEW_ENFORCEMENT", "advisory")
    update_merge.reestablish_merge_head(plan["target_sha"])
    first = owner._repo_commit_push(ctx, "Managed merge", skip_advisory_review=True)
    assert first.startswith("Review outcome returned before commit"), first
    assert tests_ran == [True]
    assert any("PREFLIGHT_BLOCKED" in str(w) and "notes.md" in str(w) for w in ctx._review_advisory)
    ref = json.loads(first.split("\n", 1)[1])["review_reference"]
    landed = owner._repo_commit_push(
        ctx, "Managed merge", review_reference=ref,
        author_disposition={"disposition": "accepted", "rationale": "Cyber Pro continuation."},
    )
    assert landed == "OK: managed committed"
    assert any("MANAGED_UPDATE_ERROR" in str(w) and "notes.md" in str(w) for w in ctx._review_advisory)
    merged = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert _git(repo, "rev-list", "--parents", "-n", "1", merged).stdout.strip().split() == [
        merged, plan["base_sha"], plan["target_sha"],
    ]


def test_conflict_marker_wider_prefix_and_single_staged_scan_reuse(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from ouroboros.tools import git_plumbing as gp
    from supervisor import update_candidate

    assert gp.blob_has_conflict_markers(b"<<<<<<<<<< ours\nx\n==========\ny\n>>>>>>>>>> theirs\n")
    assert not gp.blob_has_conflict_markers(b"Heading\n==========\nbody\n")

    repo, head, plan, tx = _materialized_conflict_tx(tmp_path, monkeypatch)
    (repo / "VERSION").write_text("1.0.0\n")
    (repo / "a.txt").write_text("resolved\n")
    _git(repo, "add", "VERSION", "a.txt")
    tree_sha = _git(repo, "write-tree").stdout.strip()
    calls = []
    orig_scan = gp.scan_staged_conflict_markers
    monkeypatch.setattr(gp, "scan_staged_conflict_markers", lambda *a, **k: (calls.append(1) or orig_scan(*a, **k)))
    ctx = SimpleNamespace(repo_dir=repo, _last_staged_marker_scan=None)
    assert gp.staged_conflict_marker_preflight(repo, ctx) is None
    assert len(calls) == 1
    ok, err = gp.managed_marker_check_for(ctx, {"binding": {"tree_sha": tree_sha}})
    assert ok and not err
    assert len(calls) == 1  # exact tree_sha reused without second cat-file --batch
    assert update_candidate.managed_assisted_marker_check() == (True, "")
