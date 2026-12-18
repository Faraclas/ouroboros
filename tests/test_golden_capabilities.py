"""Golden capability suite (#447 WS3-c).

Every case here is a POSITIVE pin drawn from a documented capinv-447 incident:
it asserts that a legitimate capability SURVIVES the immune system, not that
something is blocked. A guard change that turns any of these red is a
capability regression by definition (CHECKLISTS item 7: "name the surviving
positive path"). Deliberately NOT a framework — plain parametrized tests over
the existing entry points; the exhaustive per-branch pins live next to their
fixes (test_declared_params_honored, test_capability_effect_predicates,
test_capinv447_ws2e, test_secret_masking_egress, test_runtime_mode_core).
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
import types

import pytest

from ouroboros.tool_access import user_files_path_block_reason
from ouroboros.tools.core import _code_search, _list_files, _read_file, _write_file
from ouroboros.tools.registry import ToolContext, ToolRegistry
from ouroboros.tools import registry_guard_process


def _posix(rendered: str) -> str:
    """Listings and search hits spell paths with the host separator (JSON-escaped
    in a listing); compare them separator-agnostically."""
    return rendered.replace("\\\\", "/").replace("\\", "/")


AWS_SECRET_LINE = "aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY\n"
GITHUB_TOKEN_LINE = "token = ghp_abcdefghijklmnopqrstuvwxyz123456\n"
PEM_BLOCK = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gt\n"
    "-----END OPENSSH PRIVATE KEY-----\n"
)


@pytest.fixture()
def user_files_ctx(tmp_path, monkeypatch):
    """ROOT-principal context with an isolated user home carrying real
    credential-shaped names (В23=A: the root reads its owner's home in full;
    secret BYTES are masked at egress, names are never a read-authorization
    input)."""
    home = tmp_path / "home"
    (home / ".aws").mkdir(parents=True)
    (home / ".aws" / "credentials").write_text("[default]\n" + AWS_SECRET_LINE, encoding="utf-8")
    (home / ".bashrc").write_text("export EDITOR=vi\n", encoding="utf-8")
    monkeypatch.setenv("OUROBOROS_USER_FILES_ROOT", str(home))
    system = tmp_path / "system"
    data = tmp_path / "data"
    workspace = tmp_path / "workspace"
    for p in (system, data, workspace):
        p.mkdir()
    ctx = ToolContext(repo_dir=system, drive_root=data, workspace_root=workspace,
                      task_id="t-golden")
    return ctx, home


@pytest.fixture()
def repo_ctx(tmp_path):
    """ROOT-principal context over a real git repo (restore/append/read pins)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    drive = tmp_path / "data"
    drive.mkdir()
    return ToolContext(repo_dir=repo, drive_root=drive, task_id="t-golden")


# ---------------------------------------------------------------------------
# File names and content do not infer read authority.

def test_root_reads_credential_named_user_file_unchanged(user_files_ctx):
    ctx, home = user_files_ctx
    source = "[default]\n" + AWS_SECRET_LINE + GITHUB_TOKEN_LINE + PEM_BLOCK
    (home / ".aws" / "credentials").write_text(source, encoding="utf-8")
    out = _read_file(ctx, ".aws/credentials", root="user_files")
    from ouroboros.tools.core_file_tools import delivered_source_prefix
    assert delivered_source_prefix(ctx.last_read_view, out, len(out)) == source
    assert "SECRET_BYTES_MASKED" not in out


def test_root_lists_and_searches_credential_named_user_files(user_files_ctx):
    ctx, home = user_files_ctx
    (home / ".aws" / "credentials").write_text(
        "[default]\n" + AWS_SECRET_LINE + GITHUB_TOKEN_LINE, encoding="utf-8")
    listing = _list_files(ctx, path=".aws", root="user_files")
    assert ".aws/credentials" in _posix(listing)
    found = _code_search(ctx, "token", root="user_files", path=".aws")
    assert ".aws/credentials" in _posix(found)
    assert GITHUB_TOKEN_LINE.strip() in found and "SECRET_BYTES_MASKED" not in found
    raw = _code_search(ctx, "aws_secret_access_key", root="user_files", path=".aws")
    assert "wJalrXUtnFEMI" in raw


@pytest.mark.parametrize("operation", ["read", "list", "search"])
@pytest.mark.parametrize("relpath", [".aws/credentials", ".bashrc"])
def test_root_read_authorization_is_location_only(user_files_ctx, operation, relpath):
    # decide-level pin: for read-family operations under the owner's home the
    # authorization answer is location-only — no name-shape veto.
    ctx, home = user_files_ctx
    assert user_files_path_block_reason(ctx, home / relpath, operation=operation) == ""


# ---------------------------------------------------------------------------
# Incident A3 — "sudo" as DATA (a search pattern, a path argument) is not sudo;
# only command-head sudo is judged. `rg sudo README.md` used to be refused.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "rg sudo README.md",
    "grep -rn sudo ouroboros/",
    "ls /usr/bin/sudo",
])
def test_sudo_named_as_data_passes_the_deterministic_prefilter(tmp_path, cmd):
    registry = ToolRegistry(repo_dir=tmp_path / "repo", drive_root=tmp_path / "data")
    assert registry_guard_process._run_shell_safety_check(registry, {"cmd": cmd}, "advanced") is None


# ---------------------------------------------------------------------------
# Incident A7 — read-only git modes (stash list, config get, worktree list)
# pass the merged read allowlist instead of being treated as mutations.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "git stash list",
    "git config --get remote.origin.url",
    "git worktree list",
])
def test_git_read_modes_pass_the_read_allowlist(cmd):
    from ouroboros.tools.registry import _is_pure_read_inspection

    assert _is_pure_read_inspection(cmd) is True


# ---------------------------------------------------------------------------
# Incident A2 — INSPECTION of skill owner-state is a read and passes the
# writeish read-carve (the mention of an owner-state filename is not a write).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "rg 'schema_version' data/state/skills/",
    "grep -rn grants.json data/state/skills",
])
def test_skill_owner_state_inspection_read_passes(tmp_path, cmd):
    registry = ToolRegistry(repo_dir=tmp_path / "repo", drive_root=tmp_path / "data")
    assert registry_guard_process._run_shell_safety_check(registry, {"cmd": cmd}, "advanced") is None


# ---------------------------------------------------------------------------
# Incident G10/В25c — a partially-valid attachment set stages its valid
# members; one rejected sibling no longer voids the whole declaration.
# ---------------------------------------------------------------------------

def test_partial_attachment_set_stages_the_valid_member(tmp_path, monkeypatch):
    from ouroboros.artifacts import stage_task_attachments

    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path))
    aws = tmp_path / ".aws"
    aws.mkdir()
    (aws / "credentials").write_text("[default]\n", encoding="utf-8")
    report = tmp_path / "report.txt"
    report.write_text("findings\n", encoding="utf-8")

    drive = tmp_path / "drive"
    manifest = stage_task_attachments(drive, "task-golden",
                                      [str(aws / "credentials"), str(report)])
    assert [row["status"] for row in manifest] == ["rejected", "staged"]
    staged_rel = manifest[1]["relpath"]
    # The valid member physically lands in the artifact store.
    staged_files = [p for p in drive.rglob("*") if p.is_file()]
    assert len(staged_files) == 1 and staged_files[0].name == "report.txt"
    assert staged_rel.endswith("report.txt")


# ---------------------------------------------------------------------------
# Incident D2 — write_file(mode="append") appends on repo roots (it used to
# silently overwrite, destroying every prior chunk of a chunked write).
# ---------------------------------------------------------------------------

def test_append_mode_appends_on_repo_root(repo_ctx):
    ctx = repo_ctx
    assert _write_file(ctx, path="log.txt", content="head ",
                       root="active_workspace").startswith("✅")
    res = _write_file(ctx, path="log.txt", content="tail",
                      root="active_workspace", mode="append")
    assert res.startswith("✅") and "appended" in res
    assert (pathlib.Path(ctx.repo_dir) / "log.txt").read_text(encoding="utf-8") == "head tail"


# ---------------------------------------------------------------------------
# Incident D1 — read_file(start_char=...) is honored on the repo roots (a long
# one-line file used to re-read the identical head forever).
# ---------------------------------------------------------------------------

def test_start_char_honored_on_repo_root(repo_ctx):
    ctx = repo_ctx
    (pathlib.Path(ctx.repo_dir) / "one_line.txt").write_text(
        "0123456789ABCDEFGHIJ\n", encoding="utf-8")
    out = _read_file(ctx, "one_line.txt", root="active_workspace", start_char=10)
    assert "(from char 10 of this window)" in out
    assert out.endswith("ABCDEFGHIJ\n") and "0123456789" not in out


# ---------------------------------------------------------------------------
# Incident D8 — the protected-path gate on vcs_restore judges the DAMAGE SET;
# a directory restore whose dirty files are all unprotected still restores.
# ---------------------------------------------------------------------------

def test_vcs_restore_directory_with_only_unprotected_dirty_files_restores(repo_ctx):
    from ouroboros.tools import git as git_mod

    ctx = repo_ctx
    repo = pathlib.Path(ctx.repo_dir)
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_text("original\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    (repo / "docs" / "guide.md").write_text("dirty edit\n", encoding="utf-8")
    (repo / "docs" / "scratch.tmp").write_text("junk\n", encoding="utf-8")

    result = git_mod._restore_to_head(ctx, confirm=True, paths=["docs"])
    assert "Restored" in result, result[:200]
    assert "RESTORE_BLOCKED" not in result and "RESTORE_ERROR" not in result
    assert (repo / "docs" / "guide.md").read_text(encoding="utf-8") == "original\n"
    assert not (repo / "docs" / "scratch.tmp").exists()


def test_scoped_undo_mixed_paths_leaves_unselected_index_and_worktree_alone(repo_ctx):
    from ouroboros.tools import git as git_mod

    repo = pathlib.Path(repo_ctx.repo_dir)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo)

    tracked = repo / "tracked.txt"
    outside = repo / "outside.txt"
    added = repo / "added.txt"
    outside_added = repo / "outside_added.txt"
    loose = repo / "loose.txt"
    ignored = repo / "keep.log"
    protected = repo / "BIBLE.md"
    (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
    for path in (tracked, outside, protected):
        path.write_bytes(b"committed")
    git("add", ".")
    git("commit", "-qm", "baseline")
    for path in (tracked, outside, added, outside_added):
        path.write_bytes(b"staged")
    git("add", ".")
    for path in (tracked, outside, added, outside_added, loose, ignored, protected):
        path.write_bytes(b"working")
    selected = [tracked.name, added.name, loose.name, ignored.name]
    before = git("write-tree")
    preview = git_mod._restore_to_head(repo_ctx, paths=selected)
    assert "confirm=true" in preview
    assert added.name in preview and loose.name in preview
    assert outside.name not in preview and outside_added.name not in preview
    blocked = git_mod._restore_to_head(repo_ctx, confirm=True, paths=[*selected, protected.name])
    assert "RESTORE_BLOCKED" in blocked
    assert git("write-tree") == before
    assert all(p.read_bytes() == b"working" for p in (tracked, outside, added, outside_added, loose, ignored, protected))

    result = git_mod._restore_to_head(repo_ctx, confirm=True, paths=selected)
    assert "Restored" in result, result
    assert tracked.read_bytes() == git("show", ":tracked.txt") == b"committed"
    assert git("ls-files", "--", added.name, loose.name) == b""
    assert not added.exists() and not loose.exists()
    assert ignored.read_bytes() == b"working"
    assert outside.read_bytes() == outside_added.read_bytes() == protected.read_bytes() == b"working"
    assert git("show", ":outside.txt") == git("show", ":outside_added.txt") == b"staged"

    # Changing ignore rules via a staged .gitignore must NOT expose files that
    # were ignored during preview/protection checks to deletion by git clean.
    (repo / ".gitignore").write_text("*.log\nnotes.tmp\n", encoding="utf-8")
    git("add", ".gitignore")
    notes = repo / "notes.tmp"
    notes.write_bytes(b"ignored-during-preview")
    drop = repo / "drop.tmp"
    drop.write_bytes(b"untracked-drop")
    ig_preview = git_mod._restore_to_head(repo_ctx, confirm=False, paths=[".gitignore", "notes.tmp", "drop.tmp"])
    assert ".gitignore" in ig_preview and "drop.tmp" in ig_preview and "notes.tmp" not in ig_preview
    ig_res = git_mod._restore_to_head(repo_ctx, confirm=True, paths=[".gitignore", "notes.tmp", "drop.tmp"])
    assert "Restored 3 path(s)" in ig_res, ig_res
    assert notes.read_bytes() == b"ignored-during-preview"
    assert not drop.exists()
    assert (repo / ".gitignore").read_text(encoding="utf-8") == "*.log\n"


def test_scoped_and_full_undo_handle_staged_new_only_untracked_only_and_empty_head(repo_ctx):
    from ouroboros.tools import git as git_mod

    repo = pathlib.Path(repo_ctx.repo_dir)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo)

    # Empty root commit + untracked file: full restore must succeed without error.
    git("commit", "--allow-empty", "-qm", "empty-root")
    untracked_only = repo / "solo_untracked.txt"
    untracked_only.write_bytes(b"u")
    res_empty = git_mod._restore_to_head(repo_ctx, confirm=True)
    assert "Working directory matches HEAD." in res_empty, res_empty
    assert not untracked_only.exists()

    # Baseline tracked file + staged-new-only + untracked-only + AD/AM staged-new + full restore with staged-new.
    base = repo / "base.txt"
    base.write_bytes(b"base")
    git("add", "base.txt")
    git("commit", "-qm", "base")

    # 1. Scoped restore of ONLY a newly staged file (and AD staged-new deleted on disk),
    # confirming preview shows the AD index-only entry without mutating the index.
    staged_only = repo / "new_only.txt"
    staged_deleted = repo / "new_ad.txt"
    staged_only.write_bytes(b"s1")
    staged_deleted.write_bytes(b"s2")
    git("add", "new_only.txt", "new_ad.txt")
    staged_deleted.unlink()
    ad_preview = git_mod._restore_to_head(repo_ctx, confirm=False, paths=["new_ad.txt"])
    assert "AD new_ad.txt" in ad_preview and "confirm=true" in ad_preview, ad_preview
    assert git("show", ":new_ad.txt") == b"s2"
    res_staged = git_mod._restore_to_head(repo_ctx, confirm=True, paths=["new_only.txt", "new_ad.txt"])
    assert "Restored 2 path(s)" in res_staged, res_staged
    assert not staged_only.exists() and not staged_deleted.exists()
    assert git("ls-files", "--", "new_only.txt", "new_ad.txt") == b""

    # 2. Scoped restore of ONLY an untracked file, plus unmatched typo path stays honest
    solo = repo / "only_loose.txt"
    solo.write_bytes(b"loose")
    unmatched = git_mod._restore_to_head(repo_ctx, confirm=True, paths=["does_not_exist.txt"])
    assert "Nothing to restore" in unmatched, unmatched
    assert solo.exists()
    res_loose = git_mod._restore_to_head(repo_ctx, confirm=True, paths=["only_loose.txt"])
    assert "Restored 1 path(s)" in res_loose, res_loose
    assert not solo.exists()

    # 3. Full restore (paths=None) removes a newly staged file too
    full_new = repo / "full_staged.txt"
    full_new.write_bytes(b"staged")
    git("add", "full_staged.txt")
    res_full = git_mod._restore_to_head(repo_ctx, confirm=True)
    assert "Working directory matches HEAD." in res_full, res_full
    assert not full_new.exists()
    assert git("status", "--porcelain") == b""


def test_scoped_undo_keeps_pathspec_selector_semantics_and_honest_nested_repo_skip(repo_ctx):
    from ouroboros.tools import git as git_mod

    repo = pathlib.Path(repo_ctx.repo_dir)

    def git(*args, cwd=repo):
        return subprocess.check_output(["git", *args], cwd=cwd)

    (repo / "doc1").mkdir()
    (repo / "doc1" / "keep.txt").write_bytes(b"committed-descendant")
    git("add", ".")
    git("commit", "-qm", "dir-baseline")

    # Stage replacing directory doc1/ with regular file doc1.
    git("rm", "-rq", "doc1")
    (repo / "doc1").write_bytes(b"staged-file")
    git("add", "doc1")

    # Wildcard doc? matches only staged file doc1, NOT HEAD descendant doc1/keep.txt.
    res_glob = git_mod._restore_to_head(repo_ctx, confirm=True, paths=["doc?"])
    assert "Restored 1 path(s)" in res_glob, res_glob
    assert not (repo / "doc1").exists()
    assert git("status", "--porcelain=v1").decode("utf-8").strip() == "D  doc1/keep.txt"

    # Explicit doc1 still restores the directory and its committed descendant.
    (repo / "doc1").write_bytes(b"staged-file")
    git("add", "doc1")
    res_dir = git_mod._restore_to_head(repo_ctx, confirm=True, paths=["doc1"])
    assert "Restored 1 path(s)" in res_dir, res_dir
    assert (repo / "doc1" / "keep.txt").read_bytes() == b"committed-descendant"
    assert git("status", "--porcelain=v1") == b""

    # Untracked nested Git repository is preserved by git clean -fd and reported as RESTORE_PARTIAL.
    nested = repo / "nested_repo"
    nested.mkdir()
    git("init", "-q", cwd=nested)
    git("config", "user.email", "t@example.com", cwd=nested)
    git("config", "user.name", "T", cwd=nested)
    (nested / "child.txt").write_bytes(b"nested-work")
    git("add", ".", cwd=nested)
    git("commit", "-qm", "nested-init", cwd=nested)

    ordinary = repo / "plain_untracked.txt"
    ordinary.write_bytes(b"plain")
    res_ordinary = git_mod._restore_to_head(repo_ctx, confirm=True, paths=["plain_untracked.txt"])
    assert "Restored 1 path(s)" in res_ordinary, res_ordinary
    assert not ordinary.exists() and (nested / "child.txt").exists()

    res_nested = git_mod._restore_to_head(repo_ctx, confirm=True, paths=["nested_repo"])
    assert "RESTORE_PARTIAL" in res_nested and "nested_repo/" in res_nested, res_nested
    assert (nested / "child.txt").read_bytes() == b"nested-work"

    # Staging the nested checkout as a gitlink and restoring it removes the
    # gitlink from the index and still reports RESTORE_PARTIAL for the surviving checkout.
    git("add", "nested_repo")
    res_gitlink = git_mod._restore_to_head(repo_ctx, confirm=True, paths=["nested_repo"])
    assert "RESTORE_PARTIAL" in res_gitlink and "nested_repo/" in res_gitlink, res_gitlink
    assert git("ls-files", "--cached", "--", "nested_repo") == b""
    assert (nested / "child.txt").read_bytes() == b"nested-work"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows filenames are UTF-16, not arbitrary POSIX bytes")
def test_vcs_restore_preview_renders_non_utf8_filename_bytes(repo_ctx):
    import os
    from ouroboros.tools import git as git_mod

    repo = pathlib.Path(repo_ctx.repo_dir)
    subprocess.run(["git", "commit", "--allow-empty", "-qm", "root"], cwd=repo, check=True)
    raw_path = os.path.join(os.fsencode(str(repo)), b"bad\xffbyte.txt")
    try:
        with open(raw_path, "wb") as fh:
            fh.write(b"raw")
    except OSError as exc:
        pytest.skip(f"filesystem rejects non-UTF-8 filename bytes: {exc}")
    try:
        byte_preview = git_mod._restore_to_head(repo_ctx, confirm=False)
        assert "bad\\377byte.txt" in byte_preview and "confirm=true" in byte_preview, byte_preview
        assert "RESTORE_ERROR" not in byte_preview
    finally:
        if os.path.exists(raw_path):
            os.unlink(raw_path)


def test_scoped_undo_blocks_newly_staged_protected_path_before_mutating_batch(repo_ctx):
    from ouroboros.tools import git as git_mod

    repo = pathlib.Path(repo_ctx.repo_dir)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo)

    ordinary = repo / "ordinary.txt"
    ordinary.write_bytes(b"committed")
    git("add", "ordinary.txt")
    git("commit", "-qm", "baseline")

    ordinary.write_bytes(b"edited")
    (repo / "ouroboros" / "contracts").mkdir(parents=True)
    staged_contract = repo / "ouroboros" / "contracts" / "new_contract.py"
    staged_contract.write_bytes(b"CONTRACT = 1\n")
    git("add", "ouroboros/contracts/new_contract.py")
    before_tree = git("write-tree")

    blocked = git_mod._restore_to_head(
        repo_ctx, confirm=True, paths=["ordinary.txt", "ouroboros/contracts"],
    )
    assert "RESTORE_BLOCKED" in blocked
    assert "ouroboros/contracts/new_contract.py" in blocked
    assert ordinary.read_bytes() == b"edited"
    assert staged_contract.read_bytes() == b"CONTRACT = 1\n"
    assert git("write-tree") == before_tree


# ---------------------------------------------------------------------------
# Incident D4 — declared benign dotfiles export; .env.example is a template,
# .gitignore is project config, neither is a credential.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("component", [(".gitignore",), (".env.example",)])
def test_declared_dotfile_outputs_are_exportable(component):
    from ouroboros.tools.shell_outputs import _sensitive_output_component_reason

    assert _sensitive_output_component_reason(component) == ""


# ---------------------------------------------------------------------------
# Incident D3 — a search over a policy-pruned tree still returns the matches
# it CAN see and honestly discloses what it dropped (no silent completeness).
# ---------------------------------------------------------------------------

def test_search_over_pruned_tree_returns_matches_with_honest_drop_receipt(tmp_path, monkeypatch):
    import ouroboros.code_search_rg as rg_mod

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "match.txt").write_text("needle here\n", encoding="utf-8")
    (repo / "big.txt").write_bytes(b"needle" + b"x" * (rg_mod.MAX_FILE_SIZE_BYTES + 1))
    ctx = types.SimpleNamespace(
        drive_root=str(tmp_path / "data"), repo_dir=str(repo),
        workspace_root="", workspace_mode="", task_metadata={},
    )
    # Force the Python fallback lane deterministically (rg availability varies).
    monkeypatch.setattr(rg_mod, "search_with_rg",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("force fallback")))
    result = _code_search(ctx, "needle", root="active_workspace", path=".")
    assert "match.txt" in result                          # the search still works
    assert "were present but not searched" in result      # the drop is disclosed
    assert "oversized=1" in result


# ---------------------------------------------------------------------------
# Incident В27 — review preflight no longer demands tests for a .py change
# (e.g. comment-only); test sufficiency belongs to the reviewers (item 6).
# ---------------------------------------------------------------------------

def test_comment_only_diff_passes_review_preflight():
    from ouroboros.tools import review

    assert review._preflight_check(
        "clarify comments in the tool loop", "M  ouroboros/loop.py", "/tmp",
    ) is None


# ---------------------------------------------------------------------------
# Incident A1 — a credential-shaped NAME on an ordinary source file is not an
# authorization fact: children read it wherever the location is allowed (the
# suffix carve; conventional credential LOCATIONS like auth/ stay denied —
# that half is pinned in test_query_code.py).
# ---------------------------------------------------------------------------

def test_credential_named_ordinary_source_readable_by_children(tmp_path):
    from ouroboros.contracts.task_constraint import TaskConstraint
    from ouroboros.tool_capabilities import LOCAL_READONLY_SUBAGENT_MODE

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "token_service.py").write_text(
        "def issue_token():\n    return 'ordinary auth logic'\n", encoding="utf-8")
    ctx = ToolContext(
        repo_dir=repo, drive_root=tmp_path / "data",
        task_constraint=TaskConstraint(mode=LOCAL_READONLY_SUBAGENT_MODE),
    )
    out = _read_file(ctx, "token_service.py", root="active_workspace")
    assert "ordinary auth logic" in out
    assert "REPO_READ_BLOCKED" not in out
