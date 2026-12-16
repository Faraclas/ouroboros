"""Tests for Project Agent Autonomy: unlisted model critics (including live named
connections and path-safe seat IDs), advice-only settlement & replay, Cyber Pro
own-body composition, and disabled-handle refusal."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from ouroboros import config, model_wait, plan_record, review_ledger as ledger, reviewer_slot_config as slots
from ouroboros.tools import commit_gate, plan_review, review as review_tool, review_change, review_result
from ouroboros.tools.registry import ToolContext
from tests.review_pool_rosters import pool_roster, pool_seat, set_review_pool
from tests.test_plan_task_tool import CLEAN, _Substrate, _reply, harness  # noqa: F401
from tests.test_review_change_tool import _stage, h  # noqa: F401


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


def test_own_body_and_required_result_enforce_counted_floor_outside_cyber_pro_and_admit_advice_only_in_cyber_pro(
    h, tmp_path, monkeypatch  # noqa: F811
):
    _clear_creds(monkeypatch)
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://example.invalid/v1")
    set_review_pool(
        monkeypatch,
        pool_roster(pool_seat("review-1", "openai-compatible::claude-opus-5.5", delivery="native")),
    )
    _stage(h.project, "app.py", "x = 2\n")

    # Outside Cyber Pro (advisory): real public dispatch refuses unlisted-only own_body at $0.
    monkeypatch.setattr("ouroboros.tools.review_change.body_fact", lambda *a, **k: SimpleNamespace(body="true", how="test"))
    monkeypatch.setattr("ouroboros.tools.review_change.get_review_enforcement", lambda: "advisory")
    monkeypatch.setattr("ouroboros.tools.review_change.get_runtime_mode", lambda: "pro")
    refused = review_change._handle_review_change(
        ToolContext(repo_dir=h.project, drive_root=h.drive, task_id="t-adv-refuse"),
        root="active_workspace", subject="index", reviewers=["openai-compatible::gpt-6.2-sol"],
    )
    assert "REVIEW_PANEL_EMPTY" in refused
    assert len(h.wave.calls) == 0

    # Outside Cyber Pro: commit_gate and Required result still require a counted pool seat.
    monkeypatch.setattr("ouroboros.tools.git._current_runtime_mode", lambda: "pro")
    monkeypatch.setattr("ouroboros.tools.git_plumbing._current_runtime_mode", lambda: "pro")
    monkeypatch.setattr(config, "get_review_enforcement", lambda: "advisory")
    ctx = ToolContext(repo_dir=config.REPO_DIR, drive_root=config.DATA_DIR)
    with pytest.raises(slots.PanelCompositionError, match="REVIEW_PANEL_EMPTY"):
        commit_gate.compose_commit_panel(ctx, ["openai-compatible::gpt-6.2-sol"], "only unlisted")
    req_result = review_change.parse_request({"subject": "result", "answer": "done", "reviewers": ["openai-compatible::gpt-6.2-sol"]})
    with pytest.raises(slots.PanelCompositionError, match="REVIEW_PANEL_EMPTY"):
        review_change.compose_panel(req_result, required_root=True, strictness="advisory")

    # Counted Advisory positive path: pool seat + unlisted critic runs through public dispatch and counts pool seat.
    counted = json.loads(review_change._handle_review_change(
        ToolContext(repo_dir=h.project, drive_root=h.drive, task_id="t-counted-adv"),
        root="active_workspace", subject="index",
        reviewers=["review-1", "openai-compatible::gpt-6.2-sol"],
        reason="pairing pool seat with cross-family critic",
    ))
    assert counted["aggregate"] == "PASS"
    assert counted["panel"]["assigned"] == ["review-1"]
    assert len(counted["panel"]["additional"]) == 1
    assert len(h.wave.calls) == 1

    # Cyber Pro: explicit advice-only panel succeeds on own_body, result_required, and commit_gate.compose_commit_panel
    # with zero counted seats and NOT_PERFORMED (advice_only), never PASS.
    monkeypatch.setattr("ouroboros.tools.review_change.get_runtime_mode", lambda: "cyber_pro")
    monkeypatch.setattr("ouroboros.tools.git._current_runtime_mode", lambda: "cyber_pro")
    monkeypatch.setattr("ouroboros.tools.git_plumbing._current_runtime_mode", lambda: "cyber_pro")
    cyber_body = json.loads(review_change._handle_review_change(
        ToolContext(repo_dir=h.project, drive_root=h.drive, task_id="t-cyber-body"),
        root="active_workspace", subject="index", reviewers=["openai-compatible::gpt-6.2-sol"],
    ))
    assert cyber_body["aggregate"] == "NOT_PERFORMED"
    assert cyber_body["panel"]["assigned"] == []
    assert len(cyber_body["panel"]["additional"]) == 1
    assert ledger.load_record(h.drive, cyber_body["record_id"])["verdict"]["reason"] == "advice_only"
    assert len(h.wave.calls) == 2

    cyber_req_panel = review_change.compose_panel(req_result, required_root=True, strictness="cyber_pro")
    assert cyber_req_panel.facts["assigned"] == []
    assert len(cyber_req_panel.additional) == 1

    cyber_commit_panel = commit_gate.compose_commit_panel(ctx, ["openai-compatible::gpt-6.2-sol"], "cyber advice")
    assert cyber_commit_panel.facts["assigned"] == []
    assert len(cyber_commit_panel.additional) == 1
    with slots.composed_review_pool(cyber_commit_panel.seats):
        delivery = slots.commit_triad_delivery()
    assert delivery["additional"] == [True]
    rows = ledger.rows_from_plan(
        {"slot_ids": delivery["slot_ids"], "models": delivery["models"], "routes": delivery["routes"],
         "efforts": delivery["efforts"], "session_targets": delivery["session_targets"],
         "session_profiles": delivery["session_profiles"], "subagent_ids": delivery["subagent_ids"],
         "retrieves": delivery["retrieves"], "parts": delivery["parts"], "additional": delivery["additional"]},
        delivery["routes"],
        [{"slot_id": delivery["slot_ids"][0], "model": delivery["models"][0], "status": "responded",
          "answers": {
              "change": {"status": "responded", "verdict": "PASS", "findings": []},
              "coupling": {"status": "responded", "verdict": "PASS", "findings": []},
          }}],
    )
    verdict = ledger.reduce_wave_verdict(rows)
    assert verdict["aggregate"] == ledger.VERDICT_NOT_PERFORMED
    assert verdict["reason"] == "advice_only"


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

    # 4. Change PASS (with advisory findings) + unanswered coupling records advice_partial (not advice_failed) and is NOT reusable.
    pass_missing_coupling = ledger.build_wave_record({
        "task_id": "t-lifecycle",
        "subject": {"root_kind": "external", "root": str(tmp_path), "kind": "worktree", "diff_sha": "1" * 64, "tree_sha": "2" * 64},
        "structured": {"results": []},
        "slot_executions": {},
        "reuse_key": "reuse-partial-pass",
        "triad_raw": [{
            "slot_id": seat.slot_id, "model": seat.model, "status": "responded",
            "operation_state": "settled", "parts": ["change", "coupling"], "additional": True,
            "answers": {
                "change": {"status": "responded", "verdict": "PASS", "findings": [{"item": "code_quality", "severity": "advisory", "reason": "nit"}]},
            },
        }],
    }, surface="change", record_id="rl-partial-pass", drive_root=drive)
    assert pass_missing_coupling.verdict["reason"] == "advice_partial"
    assert pass_missing_coupling.rows[0]["answers"]["change"]["findings"][0]["reason"] == "nit"
    ledger.write_record(drive, pass_missing_coupling)
    assert ledger.find_reusable(drive, "reuse-partial-pass") is None

    # 5. Two-critic advice wave: one complete + one half-answered records advice_partial (not advice_only) and is NOT reusable.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-ant-key")
    two_panel = slots.compose_review_panel(
        ["openai-compatible::gpt-6.2-sol", "anthropic::claude-sonnet-4-6"],
        surface="change",
        strictness="advisory",
    )
    s1, s2 = two_panel.seats[0].slot, two_panel.seats[1].slot
    two_partial = ledger.build_wave_record({
        "task_id": "t-lifecycle",
        "subject": {"root_kind": "external", "root": str(tmp_path), "kind": "worktree", "diff_sha": "3" * 64, "tree_sha": "4" * 64},
        "structured": {"results": []},
        "slot_executions": {},
        "reuse_key": "reuse-two-partial",
        "triad_raw": [
            {"slot_id": s1.slot_id, "model": s1.model, "status": "responded", "operation_state": "settled",
             "parts": ["change", "coupling"], "additional": True,
             "answers": {"change": {"status": "responded", "verdict": "PASS", "findings": []},
                         "coupling": {"status": "responded", "verdict": "PASS", "findings": []}}},
            {"slot_id": s2.slot_id, "model": s2.model, "status": "responded", "operation_state": "settled",
             "parts": ["change", "coupling"], "additional": True,
             "answers": {"change": {"status": "responded", "verdict": "PASS", "findings": []}}},
        ],
    }, surface="change", record_id="rl-two-partial", drive_root=drive)
    assert two_partial.verdict["reason"] == "advice_partial"
    ledger.write_record(drive, two_partial)
    assert ledger.find_reusable(drive, "reuse-two-partial") is None

    # Both critics complete all asked parts -> advice_only and reusable at $0.
    two_complete = ledger.build_wave_record({
        "task_id": "t-lifecycle",
        "subject": {"root_kind": "external", "root": str(tmp_path), "kind": "worktree", "diff_sha": "5" * 64, "tree_sha": "6" * 64},
        "structured": {"results": []},
        "slot_executions": {},
        "reuse_key": "reuse-two-complete",
        "triad_raw": [
            {"slot_id": s1.slot_id, "model": s1.model, "status": "responded", "operation_state": "settled",
             "parts": ["change", "coupling"], "additional": True,
             "answers": {"change": {"status": "responded", "verdict": "PASS", "findings": []},
                         "coupling": {"status": "responded", "verdict": "PASS", "findings": []}}},
            {"slot_id": s2.slot_id, "model": s2.model, "status": "responded", "operation_state": "settled",
             "parts": ["change", "coupling"], "additional": True,
             "answers": {"change": {"status": "responded", "verdict": "PASS", "findings": []},
                         "coupling": {"status": "responded", "verdict": "PASS", "findings": []}}},
        ],
    }, surface="change", record_id="rl-two-complete", drive_root=drive)
    assert two_complete.verdict["reason"] == "advice_only"
    ledger.write_record(drive, two_complete)
    assert ledger.find_reusable(drive, "reuse-two-complete")["record_id"] == "rl-two-complete"


def test_plan_task_ask_objection_and_withdrawal_with_emitted_selector_under_override(harness, monkeypatch):  # noqa: F811
    from ouroboros.tools import plan_ask

    _clear_creds(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-or-key")
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("OUROBOROS_MODEL", "openai-compatible::gpt-6.2-sol")
    monkeypatch.setenv("OUROBOROS_REVIEW_ENFORCEMENT", "blocking")
    set_review_pool(monkeypatch, pool_roster())
    monkeypatch.setattr(
        plan_ask, "plan_review_slots",
        lambda default_effort="": slots.triad_delivery_slots(
            role_hint="plan reviewer", default_effort=str(default_effort or ""),
            timeout_sec=600, max_tokens=4096, default_temperature=0.2,
        ),
    )

    # 1. Empty-pool Main under model_wait override: emits "main", re-asking "main" withdraws objection.
    unlisted_id = slots.compose_review_panel(["openrouter::anthropic/claude-fable-5"], surface="plan", strictness="blocking").seats[0].slot.slot_id
    substrate = _Substrate({
        "main": _reply("Main concern", objections=[("o1", "clarify main")]),
        unlisted_id: _reply("Critic concern", objections=[("o2", "clarify critic")]),
    })
    monkeypatch.setattr("ouroboros.review_substrate.run_review_request", substrate)
    waiter = SimpleNamespace(overrides={
        "main": {"model": "openai-compatible::override-main"},
        unlisted_id: {"model": "openai-compatible::override-critic"},
    })
    monkeypatch.setattr("ouroboros.model_wait.current_model_wait", lambda: waiter)
    ctx = harness.make_ctx()
    plan_review._handle_plan_task(
        ctx, goal="Ship fix", done_when=[{"id": "d1", "claim": "passes"}],
        affected_paths=["README.md"], plan="step 1",
    )
    out1 = plan_review._handle_plan_task(ctx, ask="council", message="review plan")
    assert "- main / o1" in out1
    assert "openai-compatible::override-main / o1" not in out1
    assert "openai-compatible::gpt-6.2-sol / o1" not in out1

    # Also ask the unlisted critic while model_wait overrides its slot.model.
    out2 = plan_review._handle_plan_task(
        ctx, ask=["openrouter::anthropic/claude-fable-5"], message="second look"
    )
    assert "- openrouter::anthropic/claude-fable-5 / o2" in out2
    assert "openai-compatible::override-critic / o2" not in out2

    # Re-ask both using their emitted selectors to withdraw both objections.
    substrate.answers["main"] = _reply("Resolved", withdrawn=[("o1", "fixed")])
    substrate.answers[unlisted_id] = _reply("Resolved", withdrawn=[("o2", "fixed")])
    out3 = plan_review._handle_plan_task(
        ctx, ask=["main", "openrouter::anthropic/claude-fable-5"], message="updated"
    )
    assert "## Open objections\nnone" in out3
    assert "Nothing holds your final answer." in out3


def test_pending_review_choice_offered_for_advice_only_auto_result_under_blocking(tmp_path, monkeypatch):
    _clear_creds(monkeypatch)
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("OUROBOROS_REVIEW_ENFORCEMENT", "blocking")
    config.reset_runtime_mode_baseline_for_tests()
    config.initialize_runtime_mode_baseline("pro")
    try:
        drive = tmp_path / "drive"
        drive.mkdir()
        ctx = ToolContext(repo_dir=tmp_path, drive_root=drive, task_id="t-pending-choice")
        advice_rec = ledger.build_wave_record({
            "task_id": "t-pending-choice",
            "subject": {"root_kind": "external", "root": str(tmp_path), "kind": "result", "diff_sha": "a" * 64, "tree_sha": "b" * 64},
            "structured": {"results": []},
            "slot_executions": {},
            "triad_raw": [{
                "slot_id": "critic_1", "model": "openai-compatible::gpt-6.2-sol", "status": "pending",
                "operation_state": "in_flight", "operation_id": "op-adv", "parts": ["result"], "additional": True,
            }],
        }, surface="result", record_id="rl-pend-adv", drive_root=drive)
        ledger.write_record(drive, advice_rec)
        ctx._result_review_pending = "rl-pend-adv"
        ctx._result_review_pending_advice_only = review_result._pending_record_advice_only(ctx, "rl-pend-adv")
        assert review_result.pending_review_choice_offered(ctx) is True
        # Negative: Required root and child tasks under Blocking must NOT be offered pending_review=finish.
        monkeypatch.setenv("OUROBOROS_TASK_REVIEW_MODE", "required")
        assert review_result.pending_review_choice_offered(ctx) is False
        monkeypatch.setenv("OUROBOROS_TASK_REVIEW_MODE", "auto")
        child_ctx = ToolContext(repo_dir=tmp_path, drive_root=drive, task_id="t-pending-child")
        child_ctx.task_metadata = {"parent_task_id": "t-pending-choice"}
        child_ctx._result_review_pending = "rl-pend-adv"
        child_ctx._result_review_pending_advice_only = True
        assert review_result.pending_review_choice_offered(child_ctx) is False
        # Verify at real result_review_at_delivery under Blocking Auto with state="pending" for the exact result SHA:
        # 1) default wait reaches _collect_running; 2) explicit finish bypasses _collect_running and run_review_change.
        diff_sha = review_result.result_subject(ctx, SimpleNamespace(answer=""), governance_root=tmp_path, answer="done").diff_sha
        advice_pending = ledger.build_wave_record({
            "task_id": "t-pending-choice",
            "subject": {"root_kind": "external", "root": str(tmp_path), "kind": "result", "diff_sha": diff_sha, "tree_sha": "b" * 64},
            "structured": {"results": []}, "slot_executions": {},
            "triad_raw": [{
                "slot_id": "critic_1", "model": "openai-compatible::gpt-6.2-sol", "status": "pending",
                "operation_state": "in_flight", "operation_id": "op-adv-real", "parts": ["result"], "additional": True,
            }],
        }, surface="result", record_id="rl-pend-real", drive_root=drive)
        ledger.write_record(drive, advice_pending)
        ctx._result_review_pending = ""
        ctx._result_review_pending_advice_only = False
        collect_calls, dispatch_calls, holds = [], [], []
        monkeypatch.setattr(review_result, "_collect_running", lambda c, content, running_id, collect: collect_calls.append(running_id) or {"state": "pending", "record_id": running_id})
        monkeypatch.setattr(review_change, "run_review_change", lambda *a, **k: dispatch_calls.append(a) or {"state": "settled"})
        assert review_result.result_review_at_delivery(ctx, "done", {}, lambda msg: holds.append(msg)) is True
        assert collect_calls == ["rl-pend-real"] and dispatch_calls == []
        assert "pending_review=finish" in holds[0]
        ctx._acceptance_pending_review_choice = "finish"
        holds2 = []
        assert review_result.result_review_at_delivery(ctx, "done", {}, lambda msg: holds2.append(msg)) is False
        assert collect_calls == ["rl-pend-real"] and dispatch_calls == [] and holds2 == []

        counted_rec = ledger.build_wave_record({
            "task_id": "t-pending-choice",
            "subject": {"root_kind": "external", "root": str(tmp_path), "kind": "result", "diff_sha": "c" * 64, "tree_sha": "d" * 64},
            "structured": {"results": []},
            "slot_executions": {},
            "triad_raw": [{
                "slot_id": "review-1", "model": "openai-compatible::claude-opus-5.5", "status": "pending",
                "operation_state": "in_flight", "operation_id": "op-cnt", "parts": ["result"], "additional": False,
            }],
        }, surface="result", record_id="rl-pend-cnt", drive_root=drive)
        ledger.write_record(drive, counted_rec)
        ctx._result_review_pending = "rl-pend-cnt"
        ctx._result_review_pending_advice_only = review_result._pending_record_advice_only(ctx, "rl-pend-cnt")
        assert review_result.pending_review_choice_offered(ctx) is False
    finally:
        config.reset_runtime_mode_baseline_for_tests()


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


@pytest.mark.serial
def test_cyber_pro_commit_reviewed_pending_unlisted_critic_and_continuation(tmp_path, monkeypatch):
    import queue
    import threading
    import time
    from ouroboros import commit_admission, review_operation, review_pause, usage_accounting as ua
    from ouroboros.owner_mailbox import drain_owner_entries, write_owner_message
    from ouroboros.review_state import load_state
    from ouroboros.task_results import write_task_result
    from ouroboros.tools import git, review, review_helpers
    from ouroboros.tools.scope_review_contract import SCOPE_REQUIRED_ITEMS

    def _git(repo_dir, *args):
        return subprocess.run(["git", *args], cwd=repo_dir, check=True, capture_output=True, text=True).stdout.strip()

    _clear_creds(monkeypatch)
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("TOTAL_BUDGET", "1000")
    monkeypatch.setenv("OUROBOROS_REVIEW_ENFORCEMENT", "advisory")
    config.reset_runtime_mode_baseline_for_tests()
    config.initialize_runtime_mode_baseline("cyber_pro")
    set_review_pool(monkeypatch, pool_roster(pool_seat("review-1", "openai-compatible::claude-opus-5.5")))
    monkeypatch.setattr(review_pause, "DETACH_POLL_SEC", 0.05)

    repo, data = tmp_path / "repo", tmp_path / "data"
    repo.mkdir()
    data.mkdir()
    for args in (("init",), ("config", "user.name", "Test"), ("config", "user.email", "test@example.invalid"),
                 ("config", "core.autocrlf", "false")):
        _git(repo, *args)
    (repo / "change.py").write_text("value = 1\n", encoding="utf-8")
    (repo / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    _git(repo, "add", "change.py", "VERSION")
    _git(repo, "commit", "-m", "base")
    base_head = _git(repo, "rev-parse", "HEAD")
    (repo / "change.py").write_text("value = 2\n", encoding="utf-8")

    task_id = "cyber-pending-critic"
    write_task_result(data, task_id, "running", chat_id=7)
    ctx = ToolContext(repo_dir=repo, drive_root=data, task_id=task_id, emit_progress_fn=lambda *a, **k: None)
    ctx.task_attempt, ctx.current_task_type, ctx._loop_mailbox_seen_ids = 1, "task", set()
    ctx.branch_dev = _git(repo, "branch", "--show-current")
    ctx.owner_wait_callback = lambda *_a, **_k: "parked"
    ctx.task_lifecycle_bound = True
    monkeypatch.setattr(config, "DATA_DIR", str(data))
    monkeypatch.setattr(review_helpers, "check_worktree_readiness", lambda *a, **kw: [])
    monkeypatch.setattr(commit_admission, "release_metadata_diagnostics", lambda *a, **kw: {
        "status": "not_applicable", "findings": [], "unavailable": []})
    monkeypatch.setattr(git, "_managed_candidate_needs_proof", lambda _ctx: False)
    monkeypatch.setattr(git, "_run_review_preflight_tests", lambda *a, **k: None)
    monkeypatch.setattr(git, "_post_commit_result", lambda *a, **k: None)
    monkeypatch.setattr(git, "_auto_push", lambda *a, **k: "")
    monkeypatch.setattr(git, "commit_review_contract_fingerprint", lambda: "cyber-pending-contract")
    monkeypatch.setattr("ouroboros.tools.review_admission.admit_commit_gate_wave", lambda *_a: None)

    sent, gate, dispatches = threading.Event(), threading.Event(), []

    class PendingCritic:
        def chat(self, messages, model, model_role="", **kwargs):
            def send():
                from ouroboros.llm_attempt import require_physical_dispatch_window
                require_physical_dispatch_window()
                dispatches.append(model)
                sent.set()
                assert gate.wait(60)
                return {"ok": True}
            ua.execute_physical_attempt(
                ua.AttemptRequest(model=model, provider="test", reservation_usd=0.05),
                send, extractor=lambda _r: ({"prompt_tokens": 3, "completion_tokens": 2}, 0.01, True),
            )
            ans = {
                "change": [], "change_clean": True,
                "coupling": [{"item": item, "verdict": "PASS", "severity": "advisory", "reason": "ok"}
                             for item in sorted(SCOPE_REQUIRED_ITEMS)],
            }
            return {"content": json.dumps(ans)}, {"prompt_tokens": 3, "completion_tokens": 2}

    monkeypatch.setattr(review, "LLMClient", lambda: PendingCritic())
    outcome = {}

    def _run(key, **kw):
        with model_wait.task_model_wait_scope(task={"id": task_id, "chat_id": 7, "_attempt": 1},
                                              drive_root=data, event_queue=queue.Queue(), worker_slot_held=False):
            outcome[key] = git._commit_reviewed(
                ctx, "Cyber advice commit", paths=["change.py"],
                reviewers=["openai-compatible::gpt-6.2-sol"], skip_advisory_review=True, **kw
            )

    try:
        t = threading.Thread(target=lambda: _run("first"))
        t.start()
        assert sent.wait(60)
        write_owner_message(data, "Status?", task_id)
        t.join(60)
        assert not t.is_alive()
        assert outcome["first"].startswith("Review outcome returned before commit: reviewers are still running."), outcome["first"]
        assert _git(repo, "rev-parse", "HEAD") == base_head
        first_attempt = load_state(data).attempts[-1]
        assert first_attempt.late_result_pending is True

        _run("early_retry")
        assert outcome["early_retry"].startswith("Review outcome returned before commit: reviewers are still running."), outcome["early_retry"]
        assert len(dispatches) == 1
        assert len(load_state(data).attempts) == 1
        assert load_state(data).attempts[-1].review_retry_key == first_attempt.review_retry_key
        assert json.loads(outcome["early_retry"].split("\n", 1)[1])["review_reference"]["review_record_id"] == json.loads(
            outcome["first"].split("\n", 1)[1])["review_reference"]["review_record_id"]

        gate.set()
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            notices = [e for e in drain_owner_entries(data, task_id, set(), 1, include_acknowledged=True)
                       if str(e.get("msg_id") or "").startswith("commit-review-settled:")]
            if notices:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("settled notice did not arrive")
        assert _git(repo, "rev-parse", "HEAD") == base_head

        drain_owner_entries(data, task_id, ctx._loop_mailbox_seen_ids, 1)
        _run("rejoin")
        assert outcome["rejoin"].startswith("Review outcome returned before commit."), outcome["rejoin"]
        assert len(dispatches) == 1
        ref = json.loads(outcome["rejoin"].split("\n", 1)[1])["review_reference"]

        _run("final", review_reference=ref, author_disposition={
            "disposition": "accepted", "rationale": "Inspected advice-only unlisted critic outcome."})
        assert _git(repo, "rev-parse", "HEAD") != base_head
        assert len(dispatches) == 1
        rec = ledger.load_record(data, ref["review_record_id"])
        assert rec["panel"]["seats"] == 0
        assert len(rec["rows"]) == 1 and rec["rows"][0]["additional"] is True
        assert rec["verdict"]["aggregate"] == ledger.VERDICT_NOT_PERFORMED
        assert rec["verdict"]["reason"] == "advice_only"
        assert "continue explicitly with author_disposition" in outcome["rejoin"]
    finally:
        gate.set()
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline and [op for op in review_operation._LIVE.values() if op.task_id == task_id]:
            time.sleep(0.05)
        config.reset_runtime_mode_baseline_for_tests()
