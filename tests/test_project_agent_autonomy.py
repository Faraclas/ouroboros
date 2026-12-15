"""Tests for Project Agent Autonomy: unlisted model critics (including live named
connections and path-safe seat IDs), advice-only settlement & replay, Cyber Pro
own-body composition, and disabled-handle refusal."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from ouroboros import config, review_ledger as ledger, reviewer_slot_config as slots
from ouroboros.tools import commit_gate, review_change, review_result
from ouroboros.tools.registry import ToolContext
from tests.review_pool_rosters import pool_roster, pool_seat, set_review_pool
from tests.test_review_change_tool import h  # noqa: F401


def _clear_creds(monkeypatch):
    for key in (
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_COMPATIBLE_API_KEY",
        "OPENAI_COMPATIBLE_BASE_URL",
        "ANTHROPIC_API_KEY",
        "OUROBOROS_CONNECTIONS",
        "USE_LOCAL_MAIN",
    ):
        monkeypatch.delenv(key, raising=False)


def test_unlisted_credentialed_model_joins_as_added_critic_with_path_safe_id(monkeypatch):
    _clear_creds(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-ant-key")
    set_review_pool(
        monkeypatch,
        pool_roster(
            pool_seat("review-1", "openai-compatible::claude-opus-5.5"),
            pool_seat("consultant-2", "openai-compatible::gpt-6.2-sol"),
        ),
    )

    panel = slots.compose_review_panel(
        ["consultant-2", "anthropic::claude-sonnet-4-6"],
        "review-1 returned no verdict; adding cross-family critic",
        surface="own_body",
        strictness="advisory",
    )
    assert panel.facts["assigned"] == ["consultant-2"]
    assert len(panel.facts["additional"]) == 1
    added_seat = next(s for s in panel.seats if s.additional)
    assert added_seat.slot.subagent_id == ""
    assert added_seat.slot.model == "anthropic::claude-sonnet-4-6"
    assert "/" not in added_seat.slot.slot_id
    assert added_seat.slot.slot_id == panel.facts["additional"][0]

    # Bogus unconfigured names still fail closed as REVIEWER_UNKNOWN.
    with pytest.raises(slots.PanelCompositionError, match="REVIEWER_UNKNOWN"):
        slots.compose_review_panel(["no_such_seat"], "bad", surface="change", strictness="advisory")


def test_saved_named_connection_without_env_mirror_is_admitted_as_unlisted_critic(tmp_path, monkeypatch):
    _clear_creds(monkeypatch)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "SETTINGS_PATH", tmp_path / "settings.json")
    connections = [
        {
            "id": "azure-anth",
            "kind": "anthropic",
            "name": "azure-anth",
            "enabled": True,
            "api_key": "secret-test-key",
            "base_url": "https://foundry.invalid/anthropic/v1",
        }
    ]
    (tmp_path / "settings.json").write_text(
        json.dumps({"OUROBOROS_CONNECTIONS": json.dumps(connections)}),
        encoding="utf-8",
    )
    set_review_pool(
        monkeypatch,
        pool_roster(pool_seat("review-1", "openai-compatible::claude-opus-5.5")),
    )

    # snapshot=None uses the live connection document, even though OUROBOROS_CONNECTIONS is not in env.
    panel = slots.compose_review_panel(
        ["anthropic@azure-anth::claude-opus-5-5"],
        surface="change",
        strictness="advisory",
    )
    assert panel.facts["assigned"] == []
    added_seat = next(s for s in panel.seats if s.additional)
    assert added_seat.slot.model == "anthropic@azure-anth::claude-opus-5-5"
    assert "/" not in added_seat.slot.slot_id


def test_own_body_requires_counted_pool_seat_even_with_unlisted_critic(monkeypatch):
    _clear_creds(monkeypatch)
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://example.invalid/v1")
    set_review_pool(
        monkeypatch,
        pool_roster(pool_seat("review-1", "openai-compatible::claude-opus-5.5")),
    )

    req = review_change.parse_request({"root": "system_repo", "subject": "worktree", "reviewers": ["openai-compatible::gpt-6.2-sol"]})
    for strictness in ("advisory", "cyber_pro"):
        with pytest.raises(slots.PanelCompositionError, match="REVIEW_PANEL_EMPTY"):
            review_change.compose_panel(req, body=True, strictness=strictness)

    # Pairing a counted pool seat with an unlisted critic succeeds.
    paired = review_change.compose_panel(
        review_change.parse_request({"root": "system_repo", "subject": "worktree", "reviewers": ["review-1", "openai-compatible::gpt-6.2-sol"]}),
        body=True,
        strictness="cyber_pro",
    )
    assert paired.facts["assigned"] == ["review-1"]
    assert len(paired.additional) == 1

    # commit_reviewed still requires a counted pool seat even in Cyber Pro.
    monkeypatch.setattr("ouroboros.tools.git_plumbing._current_runtime_mode", lambda: "cyber_pro")
    ctx = ToolContext(repo_dir=config.REPO_DIR, drive_root=config.DATA_DIR)
    with pytest.raises(slots.PanelCompositionError, match="REVIEW_PANEL_EMPTY"):
        commit_gate.compose_commit_panel(ctx, ["openai-compatible::gpt-6.2-sol"], "only unlisted")


def test_unlisted_only_review_change_and_result_settle_advice_only_and_replay(h, monkeypatch):  # noqa: F811
    _clear_creds(monkeypatch)
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://example.invalid/v1")
    set_review_pool(
        monkeypatch,
        pool_roster(pool_seat("review-1", "openai-compatible::claude-opus-5.5")),
    )
    from tests.test_review_change_tool import _stage
    _stage(h.project, "app.py", "x = 2\n")

    first = h.run(root="active_workspace", subject="index", reviewers=["openai-compatible::gpt-6.2-sol"])
    assert first["reused"] is False
    assert first["aggregate"] == "NOT_PERFORMED"
    assert first["panel"]["assigned"] == []
    assert len(first["panel"]["additional"]) == 1
    rec = ledger.load_record(h.drive, first["record_id"])
    assert rec["verdict"]["reason"] == "advice_only"

    # Exact same request replays from the settled ledger record at $0.
    second = h.run(root="active_workspace", subject="index", reviewers=["openai-compatible::gpt-6.2-sol"])
    assert second["reused"] is True
    assert second["record_id"] == first["record_id"]
    assert len(h.wave.calls) == 1

    # Result surface: settled advice-only wave is visible to settled_result_record (not NOT_DISPATCHED).
    monkeypatch.setattr("ouroboros.tools.review_change.body_fact", lambda *a, **k: SimpleNamespace(body="foreign", how="test"))
    res_ctx = ToolContext(repo_dir=h.project, drive_root=h.drive, task_id="t-result")
    res = review_change.run_review_change(res_ctx, subject="result", answer="done", reviewers=["openai-compatible::gpt-6.2-sol"])
    assert res["aggregate"] == "NOT_PERFORMED"
    res_rec = ledger.load_record(h.drive, res["record_id"])
    assert res_rec["verdict"]["reason"] == "advice_only"
    diff_sha = res_rec["subject"]["diff_sha"]
    assert review_result.settled_result_record(res_ctx, diff_sha)["record_id"] == res["record_id"]


def test_preflight_reviewer_error_accepts_main_and_unlisted_credentialed_model(monkeypatch):
    _clear_creds(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-ant-key")
    set_review_pool(
        monkeypatch,
        pool_roster(pool_seat("review-1", "openai-compatible::claude-opus-5.5")),
    )

    assert commit_gate.preflight_reviewer_error("main") == ""
    assert commit_gate.preflight_reviewer_error("anthropic::claude-sonnet-4-6") == ""
    assert "not an enabled catalog row" in commit_gate.preflight_reviewer_error("no_such_seat")


def test_arbitrary_local_label_refused_as_unlisted_critic(monkeypatch):
    _clear_creds(monkeypatch)
    set_review_pool(monkeypatch, pool_roster(pool_seat("review-1", "openai-compatible::claude-opus-5.5")))
    with pytest.raises(slots.PanelCompositionError, match="REVIEWER_UNKNOWN"):
        slots.compose_review_panel(["some-typo (local)"], surface="change", strictness="advisory")
    assert "not an enabled catalog row" in commit_gate.preflight_reviewer_error("some-typo (local)")


def test_advice_only_failed_answer_not_replayed_and_interrupted_pending_settles(tmp_path, monkeypatch):
    _clear_creds(monkeypatch)
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://example.invalid/v1")
    set_review_pool(monkeypatch, pool_roster(pool_seat("review-1", "openai-compatible::claude-opus-5.5")))
    drive = tmp_path / "drive"
    drive.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", str(drive))
    ctx = ToolContext(repo_dir=tmp_path, drive_root=drive, task_id="t-lifecycle")

    # 1. Terminal parse_failure / empty answer records advice_failed and is NOT reusable or settled_result_record.
    def fake_fail(request, *, slots, **kwargs):
        return SimpleNamespace(actors=[{
            "slot_id": slots[0].slot_id, "model": slots[0].model,
            "status": "parse_failure", "operation_state": "settled", "raw_text": "", "usage": {}, "prompt_ref": {}, "response_ref": {},
        }])

    monkeypatch.setattr("ouroboros.review_substrate.run_review_request", fake_fail)
    monkeypatch.setattr("ouroboros.tools.review_change.LLMClient", lambda *a, **k: object(), raising=False)
    failed = json.loads(review_change._handle_review_change(
        ctx, subject="result", answer="draft", reviewers=["openai-compatible::gpt-6.2-sol"]
    ))
    failed_rec = ledger.load_record(drive, failed["record_id"])
    assert failed_rec["verdict"]["reason"] == "advice_failed"
    assert review_result.settled_result_record(ctx, failed_rec["subject"]["diff_sha"]) is None

    # 2. Interrupted advice-only wave stays pending, then settles cleanly via settle_from_collected.
    panel = slots.compose_review_panel(["openai-compatible::gpt-6.2-sol"], surface="change", strictness="advisory")
    seat = panel.seats[0].slot
    pending_rec = ledger.build_wave_record({
        "task_id": "t-lifecycle",
        "subject": {"root_kind": "external", "root": str(tmp_path), "kind": "worktree", "diff_sha": "d" * 64, "tree_sha": "t" * 64},
        "structured": {"results": []},
        "slot_executions": {},
        "triad_raw": [{
            "slot_id": seat.slot_id, "model": seat.model, "status": "pending",
            "operation_state": "in_flight", "operation_id": "op-1", "parts": ["change", "coupling"],
            "additional": True,
        }],
    }, surface="change", record_id="rl-pending-adv", drive_root=drive)
    assert pending_rec.state == ledger.STATE_PENDING
    assert pending_rec.verdict["reason"] == "review_late_result_pending"
    ledger.write_record(drive, pending_rec)

    settled = ledger.settle_from_collected(drive, "rl-pending-adv", [{
        "slot_id": seat.slot_id, "model": seat.model, "status": "responded",
        "operation_id": "op-1", "operation_state": "settled", "parts": ["change", "coupling"],
        "answers": {
            "change": {"status": "responded", "verdict": "PASS", "findings": []},
            "coupling": {"status": "responded", "verdict": "PASS", "findings": []},
        },
    }])
    assert settled["state"] == ledger.STATE_SETTLED
    assert settled["verdict"]["aggregate"] == ledger.VERDICT_NOT_PERFORMED
    assert settled["verdict"]["reason"] == "advice_only"

    # 3. Partial advice (critical change FAIL, unanswered coupling) records advice_partial and is NOT reusable.
    partial_rec = ledger.build_wave_record({
        "task_id": "t-lifecycle",
        "subject": {"root_kind": "external", "root": str(tmp_path), "kind": "worktree", "diff_sha": "e" * 64, "tree_sha": "f" * 64},
        "structured": {"results": []},
        "slot_executions": {},
        "reuse_key": "reuse-partial-1",
        "triad_raw": [{
            "slot_id": seat.slot_id, "model": seat.model, "status": "responded",
            "operation_state": "settled", "parts": ["change", "coupling"], "additional": True,
            "answers": {
                "change": {"status": "responded", "verdict": "FAIL", "findings": [{"item": "code_quality", "severity": "critical", "reason": "bug"}]},
            },
        }],
    }, surface="change", record_id="rl-partial-adv", drive_root=drive)
    assert partial_rec.verdict["reason"] == "advice_partial"
    ledger.write_record(drive, partial_rec)
    assert ledger.find_reusable(drive, "reuse-partial-1") is None


def test_plan_task_renders_frozen_requested_selector_for_unlisted_critic_followup(monkeypatch):
    from ouroboros.tools import plan_review
    from ouroboros import plan_record

    _clear_creds(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-or-key")
    set_review_pool(monkeypatch, pool_roster(pool_seat("review-1", "openai-compatible::claude-opus-5.5")))
    panel = slots.compose_review_panel(["openrouter::anthropic/claude-fable-5"], surface="plan", strictness="advisory")
    seat = panel.seats[0].slot
    record = plan_record.empty_record()
    record["revisions"] = [{"revision": 1, "goal": "g", "done_when": [], "affected_paths": [], "plan": "p", "body": False}]
    record["asks"] = [{
        "ask_id": "a1", "revision": 1, "ts": "2026-12-15T00:00:00Z",
        "participants": [{
            "seat_id": seat.slot_id,
            "model": "anthropic/claude-fable-5",  # normalized display model differs from requested route
            "slot": {"slot_id": seat.slot_id, "model": "openrouter::anthropic/claude-fable-5", "subagent_id": ""},
            "owner_marked": False, "status": "answered", "prose": "Concern",
            "objections": [{"id": "o1", "text": "clarify"}], "withdrawn": [],
        }],
    }]
    rendered = plan_review.render_record(record, {
        "enforcement": "advisory",
        "decision_authority": False,
        "open_objections": [{
            "seat_id": seat.slot_id, "id": "o1", "ask_id": "a1",
            "revision": 1, "holds": False, "text": "clarify",
        }],
    })
    assert "openrouter::anthropic/claude-fable-5 / o1" in rendered
    reask_panel = slots.compose_review_panel(["openrouter::anthropic/claude-fable-5"], surface="plan", strictness="advisory")
    assert reask_panel.seats[0].slot.slot_id == seat.slot_id
