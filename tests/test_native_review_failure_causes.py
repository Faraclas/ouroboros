"""Regression tests for native and packet review upstream failure cause propagation and large-panel behavior."""

from __future__ import annotations

import asyncio
import copy
import httpx
import json
import openai
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ouroboros import review_ledger as rl
from ouroboros import review_native_episode as native
from ouroboros.context_window import WindowLimit, WindowRecord
from ouroboros.review_execution import ReviewRouteKind
from ouroboros.review_records import (
    empty_response_failure_facts,
    is_non_retryable_empty_response,
    native_context_pressure_notice,
    review_failure_summary,
)
from ouroboros.review_substrate import ReviewCoordinator, ReviewRequest, ReviewSlot
from ouroboros.reviewer_window import ReviewerWindow
from ouroboros.tools.review import _collect_review_findings, _parse_model_response
from ouroboros.tools.review_multi_model import _actor_query_result, _query_model
from ouroboros.triad_review import REVIEW_TWO_PART_OBJECT_CONTRACT, parse_seat_answers
from tests.test_review_ledger import _facts


def _tool_call(name, args, call_id="call_1"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def test_native_content_filter_empty_answer_propagates_cause_end_to_end(tmp_path):
    """finish_reason=content_filter on native review-1 must never report 'No cause was recorded.' or 'settled'."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")

    llm = Mock()
    llm.chat.return_value = (
        {"role": "assistant", "content": None, "tool_calls": None},
        {
            "response_finish_reason": "content_filter",
            "prompt_tokens": 592198,
            "completion_tokens": 3288,
            "resolved_model": "openai-compatible/claude-opus-5.5",
            "provider": "openai-compatible",
        },
    )

    ctx = SimpleNamespace(repo_dir=repo, drive_root=tmp_path, task_id="t-filter", pending_events=[])
    model, payload, err = asyncio.run(
        _query_model(
            llm,
            "openai-compatible::claude-opus-5.5",
            [],
            asyncio.Semaphore(1),
            ctx=ctx,
            slot_id="review-1",
            route=ReviewRouteKind.API_CHAT,
            parts=("change", "coupling"),
            session_task="Review the staged change.",
            session_root=str(repo),
            native_retrieval=True,
            session_policy={"output_contract": REVIEW_TWO_PART_OBJECT_CONTRACT},
        )
    )
    assert llm.chat.call_count == 1
    assert payload["failure_code"] == "content_filter"
    assert "finish_reason=content_filter" in payload["reported_cause"]
    assert payload["usage"]["response_finish_reason"] == "content_filter"

    envelope = _parse_model_response(model, payload, err)
    assert envelope["failure_code"] == "content_filter"
    assert "finish_reason=content_filter" in envelope["reported_cause"]

    parsed = parse_seat_answers({"results": [envelope]}, {"review-1": ("change", "coupling")})
    row = parsed.actor_records[0].to_dict()
    assert row["status"] == "parse_failure"
    assert row["failure_code"] == "content_filter"
    assert "finish_reason=content_filter" in row["reported_cause"]

    summary = review_failure_summary(row)
    assert "No cause was recorded." not in summary
    assert "content_filter" in summary

    record = rl.build_wave_record(_facts([row], task_id="t-filter"), surface="commit_gate", drive_root=tmp_path)
    assert record.verdict["aggregate"] == "QUORUM_FAILED"
    assert record.rows[0]["failure_code"] == "content_filter"
    assert "finish_reason=content_filter" in record.rows[0]["reported_cause"]
    assert record.panel["not_reached"] == [{"seat_id": "review-1", "cause": "content_filter"}]

    ctx_collect = SimpleNamespace(pending_events=[], drive_root=tmp_path, task_id="t-filter")
    _crit, adv, _err, _raw = _collect_review_findings(
        ctx_collect, [envelope], {"slot_ids": ["review-1"], "parts": [("change", "coupling")]}
    )
    assert any("finish_reason=content_filter" in w for w in adv)


@pytest.mark.parametrize(
    "msg, usage, expected_code, non_retryable",
    [
        ({"role": "assistant", "content": None}, {"response_finish_reason": "content_filter"}, "content_filter", True),
        ({"role": "assistant", "content": "", "refusal": "Policy block"}, {"response_finish_reason": "refusal"}, "refusal", True),
        ({"role": "assistant", "content": ""}, {"response_finish_reason": "length"}, "output_limit_exhausted", True),
        (
            {"role": "assistant", "content": ""},
            {"provider_error": {"code": "429", "kind": "rate_limit", "message": "slow down"}},
            "429",
            False,
        ),
        ({"role": "assistant", "content": ""}, {"response_finish_reason": None}, "provider_incomplete_response", False),
    ],
)
def test_packet_seat_empty_cause_and_no_blind_retry_on_refusal(tmp_path, msg, usage, expected_code, non_retryable):
    llm = Mock()
    llm.chat.return_value = (msg, usage)
    request = ReviewRequest(
        surface="multi_model_review",
        goal="review",
        task_id="t-pkt",
        messages=[{"role": "user", "content": "Review diff"}],
        policy={"parts": ["change"]},
    )
    slot = ReviewSlot(slot_id="s1", model="openai-compatible::claude-opus-5.5", native_retrieval_override=False)
    run = ReviewCoordinator(llm=llm, drive_root=tmp_path).run(request, [slot])
    assert llm.chat.call_count == (1 if non_retryable else 2)
    actor = run.actors[0]
    assert actor["status"] == "empty"
    assert actor["failure_code"] == expected_code
    assert actor["reported_cause"]
    assert "No cause was recorded." not in review_failure_summary(actor)
    assert is_non_retryable_empty_response(usage, msg) is non_retryable
    assert empty_response_failure_facts(usage, msg)["failure_code"] == expected_code

    _model, payload, _err = _actor_query_result(slot.model, actor, slot.slot_id)
    assert payload["failure_code"] == expected_code
    assert payload["reported_cause"] == actor["reported_cause"]


def test_already_delivered_images_not_falsely_blamed_on_generic_400(tmp_path, monkeypatch):
    """After an image was delivered cleanly on the route, a generic 400 (e.g. >1M invalid_request_body)
    must not blame/strip that image or make a futile duplicate 400 send."""
    repo = tmp_path / "repo"
    repo.mkdir()
    img = repo / "shot.png"
    img.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc`\xf8\x0f\x00\x01\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    (repo / "src.py").write_text("print('hi')\n", encoding="utf-8")

    monkeypatch.setattr("ouroboros.vision_routing.supports_vision", lambda *a, **kw: True)
    wrec = WindowRecord(
        route_fp="fp", input=WindowLimit(936_000, "input", "Copilot"),
        total=WindowLimit(1_000_000, "total", "Copilot"), output=WindowLimit(64_000, "output", "Copilot"), reserve=64_000,
    )
    win = ReviewerWindow(936_000, "confirmed", False, "2026-12-15T03:00:00Z", "openai-compatible::gemini-4-carbon", window_record=wrec)
    monkeypatch.setattr("ouroboros.reviewer_window.resolve_reviewer_window", lambda *a, **kw: win)

    calls = []

    class OverflowAfterImageLLM:
        def chat(self, **kwargs):
            calls.append(copy.deepcopy(kwargs))
            if len(calls) == 1:
                return {"tool_calls": [_tool_call("view_image", {"path": str(img)}, "c_img")]}, {"prompt_tokens": 1000}
            if len(calls) == 2:
                return {"tool_calls": [_tool_call("read_file", {"path": "src.py"}, "c_read"), _tool_call("view_image", {"path": str(img)}, "c_img2")]}, {"prompt_tokens": 950000}
            err = openai.BadRequestError(
                "Error code: 400 - invalid request body",
                body={"error": {"code": "invalid_request_body", "message": "invalid request body"}},
                response=httpx.Response(400, request=httpx.Request("POST", "https://api.business.githubcopilot.com/chat/completions")),
            )
            err.physical_attempt_capture = SimpleNamespace(
                state="unresolved", attempt_id="att-400", provider_status_code=400, provider_code="invalid_request_body"
            )
            raise err

    request = ReviewRequest(
        surface="multi_model_review",
        goal="review",
        task_id="t-carbon",
        session_root=str(repo),
        session_task="Review the staged change.",
        policy={"output_contract": REVIEW_TWO_PART_OBJECT_CONTRACT, "parts": ["change", "coupling"]},
        no_proxy=True,
    )
    slot = ReviewSlot(
        slot_id="deep-research",
        model="openai-compatible::gemini-4-carbon",
        effort="high",
        route=ReviewRouteKind.API_CHAT,
        subagent_id="deep-research",
        native_retrieval_override=True,
    )
    run = ReviewCoordinator(llm=OverflowAfterImageLLM(), drive_root=tmp_path).run(request, [slot])
    # Must NOT blindly strip either the already-delivered image or the reopened identical pixels.
    assert len(calls) == 3
    actor = run.actors[0]
    assert actor["status"] == "error"
    assert actor["http_status"] == 400
    assert "950,000 prompt_tokens" in actor["reported_cause"]
    assert "936,000" in actor["reported_cause"]
    img_receipt = actor["usage"]["native_tool_receipts"][0]["image_attachment"]
    assert img_receipt["delivered"] is True
    assert not img_receipt.get("refused_requests")
    reopen_receipt = actor["usage"]["native_tool_receipts"][2]["image_attachment"]
    assert reopen_receipt["delivered"] is False
    assert not reopen_receipt.get("refused_requests")
    # The read_file receipt whose tool output only sat in the rejected 3rd request must stay delivered=False.
    read_receipt = actor["usage"]["native_tool_receipts"][1]
    assert read_receipt["tool"] == "read_file"
    assert read_receipt["delivered"] is False


def test_native_context_pressure_notice_fires_only_inside_working_margin(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src.py").write_text("print('ok')\n", encoding="utf-8")

    wrec = WindowRecord(
        route_fp="fp",
        input=WindowLimit(936_000, "input", "provider_metadata"),
        total=WindowLimit(1_000_000, "total", "provider_metadata"),
        output=WindowLimit(64_000, "output", "Copilot"),
        reserve=64_000,
    )
    win = ReviewerWindow(936_000, "confirmed", False, "2026-12-15T03:00:00Z", "openai-compatible::gemini-4-carbon", window_record=wrec)
    monkeypatch.setattr("ouroboros.reviewer_window.resolve_reviewer_window", lambda *a, **kw: win)

    assert native_context_pressure_notice({"window_tokens": 936_000, "window_record": {"input": {"tokens": 936_000}, "total": {"tokens": 1_000_000}}}, {"prompt_tokens": 500_000}, 64_000) is None
    assert "[CONTEXT_FACTS]" in native_context_pressure_notice({"window_tokens": 936_000, "window_record": {"input": {"tokens": 936_000}, "total": {"tokens": 1_000_000}}}, {"prompt_tokens": 850_000}, 64_000)

    calls = []

    class PacingLLM:
        def chat(self, **kwargs):
            calls.append(copy.deepcopy(kwargs))
            if len(calls) == 1:
                return {"tool_calls": [_tool_call("read_file", {"path": "src.py"}, "r1")]}, {"prompt_tokens": 500_000}
            if len(calls) == 2:
                return {"tool_calls": [_tool_call("read_file", {"path": "src.py"}, "r2")]}, {"prompt_tokens": 850_000}
            return {"content": '{"change": [], "change_clean": true, "coupling": []}'}, {"prompt_tokens": 860_000}

    request = ReviewRequest(
        surface="multi_model_review",
        goal="review",
        task_id="t-pace",
        session_root=str(repo),
        session_task="Review.",
        policy={"output_contract": REVIEW_TWO_PART_OBJECT_CONTRACT, "parts": ["change", "coupling"]},
        no_proxy=True,
    )
    slot = ReviewSlot(
        slot_id="deep-research",
        model="openai-compatible::gemini-4-carbon",
        max_tokens=64_000,
        route=ReviewRouteKind.API_CHAT,
        subagent_id="deep-research",
        native_retrieval_override=True,
    )
    from ouroboros.review_execution import ReviewAssignment

    native.NativeToolRoundReviewExecutor(ReviewAssignment(request=request, slot=slot, call_id="op-pace"), llm=PacingLLM()).execute()
    # Round 2 (after 500k tokens) has no notice; Round 3 (after 850k >= 936k - 117k) sees [CONTEXT_FACTS].
    assert "[CONTEXT_FACTS]" not in str(calls[1]["messages"])
    assert "[CONTEXT_FACTS]" in str(calls[2]["messages"][-1]["content"])
    assert "850,000 prompt_tokens" in str(calls[2]["messages"][-1]["content"])
    assert "compact_context" in str(calls[2]["messages"][-1]["content"])


def test_post_compaction_margin_and_commentary_emit_pressure_notice_and_route_guard(tmp_path, monkeypatch):
    from ouroboros.reviewer_window import reviewer_input_limit, window_usable_input

    w_out = WindowRecord(
        route_fp="fp", total=WindowLimit(1_000_000, "total", "Copilot"),
        output=WindowLimit(32_000, "output", "Copilot"), reserve=32_000,
    )
    rw_out = ReviewerWindow(1_000_000, "confirmed", False, "2026-12-15T03:00:00Z", "m", window_record=w_out)
    assert window_usable_input({"window_tokens": 1_000_000, "window_record": {"total": {"tokens": 1_000_000}, "output": {"tokens": 32_000}}}, 64_000) == reviewer_input_limit(rw_out.sizing_window(0), 64_000) == 936_000
    assert window_usable_input(rw_out, 64_000) == 936_000
    assert window_usable_input({"window_tokens": 1_000_000, "window_record": {}}, 64_000) == 936_000
    assert native_context_pressure_notice(
        {"window_tokens": 936_000, "window_record": {"input": {"tokens": 936_000}}},
        {"prompt_tokens": 900_000, "requested_model": "openai-compatible::gemini-4-carbon", "requested_profile": ""},
        64_000,
        current_model="openai-compatible::claude-opus-5.5",
    ) is None

    repo = tmp_path / "repo"
    drive = tmp_path / "drive"
    repo.mkdir()
    drive.mkdir()
    (repo / "src.py").write_text("x = 1\n" * 400, encoding="utf-8")
    wrec = WindowRecord(
        route_fp="fp",
        input=WindowLimit(936_000, "input", "provider_metadata"),
        total=WindowLimit(1_000_000, "total", "provider_metadata"),
        output=WindowLimit(64_000, "output", "Copilot"),
        reserve=64_000,
    )
    win = ReviewerWindow(936_000, "confirmed", False, "2026-12-15T03:00:00Z", "openai-compatible::gemini-4-carbon", window_record=wrec)
    monkeypatch.setattr("ouroboros.reviewer_window.resolve_reviewer_window", lambda *a, **kw: win)

    calls = []

    class PostFoldLLM:
        def chat(self, **kwargs):
            calls.append(copy.deepcopy(kwargs))
            if len(calls) == 1:
                return {"tool_calls": [_tool_call("read_file", {"path": "src.py"}, "r1")]}, {"prompt_tokens": 850_000}
            if len(calls) == 2:
                return {"tool_calls": [_tool_call("compact_context", {"working_note": "kept src.py", "keep_unit_ids": []}, "c1")]}, {"prompt_tokens": 850_000}
            if len(calls) == 3:
                return {"tool_calls": [_tool_call("read_file", {"path": "src.py"}, "r2")]}, {"prompt_tokens": 860_000}
            if len(calls) == 4:
                return {"content": "Still reviewing without tool calls.", "tool_calls": None}, {"prompt_tokens": 870_000}
            return {"content": '{"change": [], "change_clean": true, "coupling": []}'}, {"prompt_tokens": 880_000}

    request = ReviewRequest(
        surface="multi_model_review", goal="review", task_id="t-post-fold",
        session_root=str(repo), session_task="Review.",
        policy={"output_contract": REVIEW_TWO_PART_OBJECT_CONTRACT, "parts": ["change", "coupling"], "native_data_root": str(drive)},
        no_proxy=True,
    )
    slot = ReviewSlot(
        slot_id="deep-research", model="openai-compatible::gemini-4-carbon",
        max_tokens=64_000, route=ReviewRouteKind.API_CHAT, subagent_id="deep-research",
        native_retrieval_override=True,
    )
    from ouroboros.review_execution import ReviewAssignment

    native.NativeToolRoundReviewExecutor(ReviewAssignment(request=request, slot=slot, call_id="op-fold", custody_root=drive), llm=PostFoldLLM()).execute()
    # Round 3 (sent after successful compaction in round 2) must NOT carry a stale pressure notice.
    assert "[CONTEXT_FACTS]" not in str(calls[2]["messages"][-1]["content"])
    # Round 4 (sent after round 3 read_file pushed tokens back into margin) MUST fire even though _view_receipt was previously "applied".
    assert "[CONTEXT_FACTS]" in str(calls[3]["messages"][-1]["content"])
    assert "860,000 prompt_tokens" in str(calls[3]["messages"][-1]["content"])
    # Round 5 (sent after round 4 non-final commentary) MUST carry both COMPLETION_REMINDER and [CONTEXT_FACTS].
    assert "[CONTEXT_FACTS]" in str(calls[4]["messages"][-1]["content"])
    assert "870,000 prompt_tokens" in str(calls[4]["messages"][-1]["content"])


def test_http200_provider_body_error_does_not_confirm_receipts_or_staged_outputs(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    ack_calls = []
    monkeypatch.setattr("ouroboros.delegate_output.acknowledge_staged_output_delivery", lambda *a, **kw: ack_calls.append((a, kw)))
    calls = []

    class BodyErrLLM:
        def chat(self, **kwargs):
            calls.append(copy.deepcopy(kwargs))
            if len(calls) == 1:
                return {"tool_calls": [_tool_call("read_file", {"path": "a.py"}, "r1")]}, {"prompt_tokens": 100}
            if len(calls) == 2:
                ex._pending_staged_reads.append(("exec1", {"k": 1}, None))
            return {"content": None, "tool_calls": None}, {
                "prompt_tokens": 200,
                "provider_error": {"kind": "rate_limit", "code": "upstream_429", "message": "upstream rate limit"},
            }

    request = ReviewRequest(
        surface="multi_model_review", goal="review", task_id="t-body-err",
        session_root=str(repo), session_task="Review.",
        policy={"output_contract": REVIEW_TWO_PART_OBJECT_CONTRACT, "parts": ["change", "coupling"]},
        no_proxy=True,
    )
    slot = ReviewSlot(
        slot_id="deep-research", model="openai-compatible::gemini-4-carbon",
        max_tokens=64_000, route=ReviewRouteKind.API_CHAT, subagent_id="deep-research",
        native_retrieval_override=True,
    )
    from ouroboros.review_execution import ReviewAssignment

    ex = native.NativeToolRoundReviewExecutor(ReviewAssignment(request=request, slot=slot, call_id="op-body-err"), llm=BodyErrLLM())
    attempt = ex.execute()
    assert attempt.usage["native_tool_receipts"][0]["delivered"] is False
    assert ack_calls == []
    assert len(ex._pending_staged_reads) == 2
    assert attempt.usage["provider_error"]["code"] == "upstream_429"


def test_emit_review_run_errors_keeps_nonempty_malformed_separate_from_empty_content_filter(tmp_path):
    from ouroboros.review_substrate import ReviewActorRecord
    from ouroboros.triad_review import emit_review_run_errors

    ctx = SimpleNamespace(drive_root=tmp_path, root_task_id="t-err")
    request = ReviewRequest(surface="multi_model_review", goal="review", task_id="t-err", resolved_wave_id="wave-1")
    nonempty_actor = ReviewActorRecord(
        slot_id="consultant-2",
        model="openai-compatible::gpt-6.2-sol",
        status="ok",
        parse_status="malformed",
        raw_text="Prose instead of JSON.",
        reason="Missing JSON envelope.",
        usage={"response_finish_reason": "stop"},
    )
    empty_actor = ReviewActorRecord(
        slot_id="review-1",
        model="openai-compatible::claude-opus-5.5",
        status="empty",
        parse_status="empty",
        raw_text="",
        usage={"response_finish_reason": "content_filter"},
    )
    emit_review_run_errors(ctx, request, [nonempty_actor, empty_actor], drive_root=tmp_path)
    events = [json.loads(line) for line in (tmp_path / "logs" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    by_slot = {ev["slot_id"]: ev for ev in events}
    assert by_slot["consultant-2"]["failure_code"] == "review_parse_failure"
    assert "empty response" not in by_slot["consultant-2"]["reported_cause"].lower()
    assert by_slot["review-1"]["failure_code"] == "content_filter"
    assert "finish_reason=content_filter" in by_slot["review-1"]["reported_cause"]


def test_run_system_review_preserves_native_content_filter_cause(tmp_path, monkeypatch):
    from ouroboros.reviewer_slot_config import ConfiguredReviewerSlot
    from ouroboros.tools.review_change import run_system_review

    repo = tmp_path / "repo"
    drive = tmp_path / "drive"
    repo.mkdir()
    drive.mkdir()
    (repo / "BIBLE.md").write_text("# Bible\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "ARCHITECTURE.md").write_text("# Arch\n", encoding="utf-8")
    (repo / "docs" / "DEVELOPMENT.md").write_text("# Dev\n", encoding="utf-8")
    slot = ConfiguredReviewerSlot(slot_id="review-1", kind="api_chat", target_id="openai-compatible::claude-opus-5.5")
    monkeypatch.setattr("ouroboros.tools.review_change.system_review_row", lambda *a, **kw: slot)
    monkeypatch.setattr("ouroboros.tools.review_change._system_tree", lambda _sys: ("tree123", "head123"))
    monkeypatch.setattr("ouroboros.tools.review_change.body_fact", lambda *a, **kw: SimpleNamespace(body="test", how="git"))
    monkeypatch.setattr("ouroboros.tools.review_change.layer_for", lambda _f: "body")
    monkeypatch.setattr("ouroboros.tools.review_change.get_review_enforcement", lambda: "advisory")
    monkeypatch.setattr("ouroboros.deep_self_review._retrieving_task", lambda *a, **kw: (
        "Review", {"memory": {"inlined": 0, "total": 0, "dispositions": {}}, "bible_chars": 8, "required_sources": [], "governance_manifest": []},
    ))
    monkeypatch.setattr("ouroboros.deep_self_review._api_route_model", lambda row: ("", row.target_id))
    exec_records = []
    monkeypatch.setattr("ouroboros.deep_self_review._record_execution", lambda s, u, **kw: exec_records.append((s.slot_id, u, kw)))

    class FilteredLLM:
        def chat(self, **kwargs):
            return {"content": None, "tool_calls": None}, {"response_finish_reason": "content_filter"}

    ctx = SimpleNamespace(repo_dir=repo, drive_root=drive, task_id="t-sys", root_task_id="t-sys", emit_progress_fn=lambda _t: None)
    out = run_system_review(ctx, reviewer="review-1", llm=FilteredLLM())
    assert "finish_reason=content_filter" in out["report"]
    assert out["usage"]["failure_code"] == "content_filter"
    assert "finish_reason=content_filter" in out["usage"]["reported_cause"]
    events = [json.loads(line) for line in (drive / "logs" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert events[-1]["failure_code"] == "content_filter"
    assert "finish_reason=content_filter" in events[-1]["reported_cause"]
    assert exec_records and exec_records[0][2]["status"] == "error"
    assert "finish_reason=content_filter" in exec_records[0][2]["error"]


def test_http200_provider_error_with_partial_payload_aborts_episode_and_preserves_custody(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    calls = []

    class PartialErrLLM:
        def chat(self, **kwargs):
            calls.append(copy.deepcopy(kwargs))
            if len(calls) == 1:
                return {"tool_calls": [_tool_call("read_file", {"path": "a.py"}, "r1")]}, {"prompt_tokens": 100}
            return {
                "content": '{"change": [], "change_clean": true, "coupling": []}',
                "tool_calls": [_tool_call("submit_review", {"answer": '{"change": [], "change_clean": true, "coupling": []}'}, "s1")],
            }, {"prompt_tokens": 200, "provider_error": {"kind": "rate_limit", "code": "upstream_429", "message": "rate limited"}}

    request = ReviewRequest(
        surface="multi_model_review", goal="review", task_id="t-partial-err",
        session_root=str(repo), session_task="Review.",
        policy={"output_contract": REVIEW_TWO_PART_OBJECT_CONTRACT, "parts": ["change", "coupling"]},
        no_proxy=True,
    )
    slot = ReviewSlot(
        slot_id="deep-research", model="openai-compatible::gemini-4-carbon",
        max_tokens=64_000, route=ReviewRouteKind.API_CHAT, subagent_id="deep-research",
        native_retrieval_override=True,
    )
    from ouroboros.review_execution import ReviewAssignment

    attempt = native.NativeToolRoundReviewExecutor(
        ReviewAssignment(request=request, slot=slot, call_id="op-partial-err"), llm=PartialErrLLM(),
    ).execute()
    assert len(calls) == 2
    assert attempt.raw_text == ""
    assert attempt.usage["native_end_reason"] == "provider_error"
    assert attempt.usage["native_tool_receipts"][0]["delivered"] is False


def test_system_review_commentary_then_content_filter_and_real_execution_projection(tmp_path, monkeypatch):
    from ouroboros.reviewer_slot_config import ConfiguredReviewerSlot
    from ouroboros.review_substrate import ReviewActorRecord
    from ouroboros.tools.review_change import run_system_review

    repo = tmp_path / "repo"
    drive = tmp_path / "drive"
    repo.mkdir()
    drive.mkdir()
    (repo / "BIBLE.md").write_text("# Bible\n", encoding="utf-8")
    slot = ConfiguredReviewerSlot(slot_id="review-1", kind="api_chat", target_id="openai-compatible::claude-opus-5.5")
    monkeypatch.setattr("ouroboros.tools.review_change.system_review_row", lambda *a, **kw: slot)
    monkeypatch.setattr("ouroboros.tools.review_change._system_tree", lambda _sys: ("tree123", "head123"))
    monkeypatch.setattr("ouroboros.tools.review_change.body_fact", lambda *a, **kw: SimpleNamespace(body="test", how="git"))
    monkeypatch.setattr("ouroboros.tools.review_change.layer_for", lambda _f: "body")
    monkeypatch.setattr("ouroboros.tools.review_change.get_review_enforcement", lambda: "advisory")
    monkeypatch.setattr("ouroboros.deep_self_review._retrieving_task", lambda *a, **kw: (
        "Review", {"memory": {"inlined": 0, "total": 0, "dispositions": {}}, "bible_chars": 8, "required_sources": [], "governance_manifest": []},
    ))
    monkeypatch.setattr("ouroboros.deep_self_review._api_route_model", lambda row: ("", row.target_id))
    recorded_rows = []
    monkeypatch.setattr(
        "ouroboros.reviewer_slot_config.record_reviewer_slot_executions",
        lambda surf, actors, slots: recorded_rows.extend((surf, a) for a in actors),
    )

    calls = []

    class CommentaryThenFilterLLM:
        def chat(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return {"content": "Initial draft findings.", "tool_calls": None}, {"response_finish_reason": "stop"}
            return {"content": None, "tool_calls": None}, {"response_finish_reason": "content_filter"}

    ctx = SimpleNamespace(repo_dir=repo, drive_root=drive, task_id="t-sys2", root_task_id="t-sys2", emit_progress_fn=lambda _t: None)
    out = run_system_review(ctx, reviewer="review-1", llm=CommentaryThenFilterLLM())
    assert "Initial draft findings." in out["report"]
    assert "INCOMPLETE" in out["report"] and "finish_reason=content_filter" in out["report"]
    assert out["usage"]["failure_code"] == "content_filter"
    assert "finish_reason=content_filter" in out["usage"]["reported_cause"]
    assert out["rows"][0]["failure_code"] == "content_filter"
    assert "finish_reason=content_filter" in out["rows"][0]["reported_cause"]
    assert recorded_rows and isinstance(recorded_rows[0][1], ReviewActorRecord)
    assert recorded_rows[0][1].failure_code == "content_filter"
    assert "finish_reason=content_filter" in recorded_rows[0][1].reported_cause


def test_reprepare_model_switch_strips_old_pressure_notice_and_blocks_mismatched_400(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src.py").write_text("print('ok')\n", encoding="utf-8")
    w_a = ReviewerWindow(936_000, "confirmed", False, "2026-12-15T03:00:00Z", "model-a",
                         window_record=WindowRecord(route_fp="a", input=WindowLimit(936_000, "input", "A"), reserve=64_000))
    w_b = ReviewerWindow(128_000, "confirmed", False, "2026-12-15T03:00:00Z", "model-b",
                         window_record=WindowRecord(route_fp="b", input=WindowLimit(128_000, "input", "B"), reserve=64_000))
    monkeypatch.setattr(
        "ouroboros.reviewer_window.resolve_reviewer_window",
        lambda model, **kw: w_b if "model-b" in str(model) else w_a,
    )

    calls = []

    class SwitchLLM:
        def chat(self, **kwargs):
            calls.append(copy.deepcopy(kwargs))
            if len(calls) == 1:
                return {"tool_calls": [_tool_call("read_file", {"path": "src.py"}, "r1")]}, {"prompt_tokens": 850_000}
            req = httpx.Request("POST", "https://api.example.invalid/v1/chat/completions")
            resp = httpx.Response(400, request=req, json={"error": {"message": "invalid request body", "code": "invalid_request_body"}})
            raise openai.BadRequestError("Error code: 400 - invalid request body", response=resp, body=resp.json())

    request = ReviewRequest(
        surface="multi_model_review", goal="review", task_id="t-switch",
        session_root=str(repo), session_task="Review.",
        policy={"output_contract": REVIEW_TWO_PART_OBJECT_CONTRACT, "parts": ["change", "coupling"]},
        no_proxy=True,
    )
    slot = ReviewSlot(
        slot_id="deep-research", model="model-a", max_tokens=64_000,
        route=ReviewRouteKind.API_CHAT, subagent_id="deep-research", native_retrieval_override=True,
    )
    from ouroboros.review_execution import ReviewAssignment

    ex = native.NativeToolRoundReviewExecutor(ReviewAssignment(request=request, slot=slot, call_id="op-sw"), llm=SwitchLLM())
    # Run round 1 only, then simulate wait-switch reprepare to model-b before round 2 sends.
    orig_chat = ex.llm.chat

    class OneShotThenSwitchLLM:
        def chat(self, **kwargs):
            if len(calls) == 1:
                # Re-prepare onto model-b right before round 2 sends, mimicking wait-switch.
                prepared = ex._reprepare_model_call({"model": "model-b", "messages": kwargs["messages"], "tools": kwargs.get("tools")}, messages=kwargs["messages"])
                kwargs["messages"] = prepared["messages"]
            return orig_chat(**kwargs)

    ex.llm = OneShotThenSwitchLLM()
    with pytest.raises(openai.BadRequestError):
        ex.execute()
    assert len(calls) == 2
    assert "[CONTEXT_FACTS]" not in str(calls[1]["messages"][-1]["content"])
    # Simulate coordinator _run_slot exception projection with eff_slot == model-b.
    from ouroboros.reviewer_window import previous_request_matches_slot, window_usable_input
    nc = ex.failure_custody()["native_context"]
    eff_slot = ex.assignment.slot
    assert not previous_request_matches_slot(nc["previous_request"], model=eff_slot.model, profile=eff_slot.session_profile)
    assert window_usable_input(nc["window"], eff_slot.max_tokens) == 128_000


def test_filtered_second_turn_does_not_confirm_receipts_or_execute_blocked_payload(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    ack_calls = []
    monkeypatch.setattr("ouroboros.delegate_output.acknowledge_staged_output_delivery", lambda *a, **kw: ack_calls.append((a, kw)))
    calls = []

    class FilteredSecondTurnLLM:
        def chat(self, **kwargs):
            calls.append(copy.deepcopy(kwargs))
            if len(calls) == 1:
                return {"tool_calls": [_tool_call("read_file", {"path": "a.py"}, "r1")]}, {"prompt_tokens": 100}
            return {
                "content": "   ",
                "tool_calls": [_tool_call("submit_review", {"answer": '{"change": [], "change_clean": true, "coupling": []}'}, "s1")],
            }, {"prompt_tokens": 200, "response_finish_reason": "content_filter"}

    request = ReviewRequest(
        surface="multi_model_review", goal="review", task_id="t-filt2",
        session_root=str(repo), session_task="Review.",
        policy={"output_contract": REVIEW_TWO_PART_OBJECT_CONTRACT, "parts": ["change", "coupling"]},
        no_proxy=True,
    )
    slot = ReviewSlot(
        slot_id="review-1", model="openai-compatible::claude-opus-5.5",
        max_tokens=64_000, route=ReviewRouteKind.API_CHAT, subagent_id="review-1",
        native_retrieval_override=True,
    )
    from ouroboros.review_execution import ReviewAssignment

    ex = native.NativeToolRoundReviewExecutor(ReviewAssignment(request=request, slot=slot, call_id="op-filt2"), llm=FilteredSecondTurnLLM())
    attempt = ex.execute()
    assert attempt.raw_text == ""
    assert attempt.usage["response_finish_reason"] == "content_filter"
    assert attempt.usage["native_tool_receipts"][0]["delivered"] is False
    assert ack_calls == []
    assert len(ex._pending_staged_reads) == 1


def test_copilot_rejected_response_preserves_report_draft_and_cause(tmp_path, monkeypatch):
    from ouroboros.copilot_responses import _copilot_responses_to_chat_completion
    from ouroboros.reviewer_slot_config import ConfiguredReviewerSlot
    from ouroboros.tools.review_change import run_system_review

    repo = tmp_path / "repo"
    drive = tmp_path / "drive"
    repo.mkdir()
    drive.mkdir()
    (repo / "BIBLE.md").write_text("# Bible\n", encoding="utf-8")
    slot = ConfiguredReviewerSlot(slot_id="consultant-2", kind="api_chat", target_id="openai-compatible::gpt-6.2-sol")
    monkeypatch.setattr("ouroboros.tools.review_change.system_review_row", lambda *a, **kw: slot)
    monkeypatch.setattr("ouroboros.tools.review_change._system_tree", lambda _sys: ("tree123", "head123"))
    monkeypatch.setattr("ouroboros.tools.review_change.body_fact", lambda *a, **kw: SimpleNamespace(body="test", how="git"))
    monkeypatch.setattr("ouroboros.tools.review_change.layer_for", lambda _f: "body")
    monkeypatch.setattr("ouroboros.tools.review_change.get_review_enforcement", lambda: "advisory")
    monkeypatch.setattr("ouroboros.deep_self_review._retrieving_task", lambda *a, **kw: (
        "Review", {"memory": {"inlined": 0, "total": 0, "dispositions": {}}, "bible_chars": 8, "required_sources": [], "governance_manifest": []},
    ))
    monkeypatch.setattr("ouroboros.deep_self_review._api_route_model", lambda row: ("", row.target_id))
    monkeypatch.setattr("ouroboros.reviewer_slot_config.record_reviewer_slot_executions", lambda *a, **kw: None)

    calls = []

    class ResponsesFilterLLM:
        def chat(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return {"content": "Responses draft findings.", "tool_calls": None}, {
                    "response_finish_reason": "stop",
                    "ledger_attempt_ids": ["att-draft-1"],
                    "cost": 0.05,
                    "cost_final": True,
                }
            try:
                _copilot_responses_to_chat_completion(
                    {"id": "resp_1", "status": "incomplete", "incomplete_details": {"reason": "content_filter"}, "output": []},
                    "gpt-6.2-sol",
                )
            except Exception as exc:
                exc.ledger_attempt_ids = ["att-filter-2"]
                exc.physical_attempt_capture = SimpleNamespace(state="settled", attempt_id="att-filter-2")
                raise

    ctx = SimpleNamespace(repo_dir=repo, drive_root=drive, task_id="t-resp", root_task_id="t-resp", emit_progress_fn=lambda _t: None)
    out = run_system_review(ctx, reviewer="consultant-2", llm=ResponsesFilterLLM())
    assert "Responses draft findings." in out["report"]
    assert "INCOMPLETE" in out["report"] and "empty_answer (content_filter)" in out["report"]
    assert out["usage"]["failure_code"] == "content_filter"
    assert out["usage"]["ledger_attempt_ids"] == ["att-draft-1", "att-filter-2"]
    assert out["usage"]["cost_final"] is False
    assert out["rows"][0]["failure_code"] == "content_filter"


def test_same_label_use_local_switch_blocks_mismatched_notice_and_400_projection(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    drive = tmp_path / "drive"
    repo.mkdir()
    drive.mkdir()
    (repo / "src.py").write_text("print('ok')\n", encoding="utf-8")
    w_remote = ReviewerWindow(936_000, "confirmed", False, "2026-12-15T03:00:00Z", "shared-name",
                              window_record=WindowRecord(route_fp="r", input=WindowLimit(936_000, "input", "R"), reserve=64_000))
    w_local = ReviewerWindow(32_000, "confirmed", False, "2026-12-15T03:00:00Z", "shared-name",
                             window_record=WindowRecord(route_fp="l", input=WindowLimit(32_000, "input", "L"), reserve=8_000))
    monkeypatch.setattr(
        "ouroboros.reviewer_window.resolve_reviewer_window",
        lambda model, use_local=None, **kw: w_local if use_local else w_remote,
    )

    calls = []

    class SameLabelSwitchLLM:
        def chat(self, **kwargs):
            calls.append(copy.deepcopy(kwargs))
            if len(calls) == 1:
                return {"tool_calls": [_tool_call("read_file", {"path": "src.py"}, "r1")]}, {"prompt_tokens": 850_000}
            req = httpx.Request("POST", "https://api.example.invalid/v1/chat/completions")
            resp = httpx.Response(400, request=req, json={"error": {"message": "invalid request body", "code": "invalid_request_body"}})
            raise openai.BadRequestError("Error code: 400 - invalid request body", response=resp, body=resp.json())

    request = ReviewRequest(
        surface="multi_model_review", goal="review", task_id="t-local-sw",
        session_root=str(repo), session_task="Review.",
        policy={"output_contract": REVIEW_TWO_PART_OBJECT_CONTRACT, "parts": ["change", "coupling"]},
        no_proxy=True,
    )
    slot = ReviewSlot(
        slot_id="deep-research", model="shared-name", max_tokens=64_000,
        route=ReviewRouteKind.API_CHAT, subagent_id="deep-research", native_retrieval_override=True, use_local=False,
    )
    from ouroboros.review_execution import ReviewAssignment

    ex = native.NativeToolRoundReviewExecutor(ReviewAssignment(request=request, slot=slot, call_id="op-lsw"), llm=SameLabelSwitchLLM())
    orig_chat = ex.llm.chat

    class HookedLLM:
        def chat(self, **kwargs):
            if len(calls) == 1:
                prepared = ex._reprepare_model_call({"model": "shared-name", "use_local": True, "messages": kwargs["messages"], "tools": kwargs.get("tools")}, messages=kwargs["messages"])
                kwargs["messages"] = prepared["messages"]
            return orig_chat(**kwargs)

    ex.llm = HookedLLM()
    monkeypatch.setattr("ouroboros.review_substrate._review_route_executor", lambda *a, **kw: ex)
    run = ReviewCoordinator(llm=HookedLLM(), drive_root=drive).run(request, [slot])
    assert len(calls) == 2
    assert "[CONTEXT_FACTS]" not in str(calls[1]["messages"][-1]["content"])
    assert "declared usable input limit" not in run.actors[0]["reported_cause"]
    err_env = {**dict(run.actors[0]), "reported_cause": "exceeded usable limit"}
    _crit, adv, _err, _raw = _collect_review_findings(
        SimpleNamespace(pending_events=[], drive_root=drive, task_id="t-local-sw"),
        [err_env],
        {"slot_ids": ["deep-research"], "parts": [("change", "coupling")]},
    )
    assert any("exceeded usable limit" in w for w in adv)


def test_copilot_rejected_response_without_draft_and_packet_seat_preserve_cause(tmp_path, monkeypatch):
    from ouroboros.copilot_responses import _copilot_responses_to_chat_completion
    from ouroboros.reviewer_slot_config import ConfiguredReviewerSlot
    from ouroboros.tools.review_change import run_system_review

    repo = tmp_path / "repo"
    drive = tmp_path / "drive"
    repo.mkdir()
    drive.mkdir()
    (repo / "BIBLE.md").write_text("# Bible\n", encoding="utf-8")
    slot_cfg = ConfiguredReviewerSlot(slot_id="consultant-2", kind="api_chat", target_id="openai-compatible::gpt-6.2-sol")
    monkeypatch.setattr("ouroboros.tools.review_change.system_review_row", lambda *a, **kw: slot_cfg)
    monkeypatch.setattr("ouroboros.tools.review_change._system_tree", lambda _sys: ("tree123", "head123"))
    monkeypatch.setattr("ouroboros.tools.review_change.body_fact", lambda *a, **kw: SimpleNamespace(body="test", how="git"))
    monkeypatch.setattr("ouroboros.tools.review_change.layer_for", lambda _f: "body")
    monkeypatch.setattr("ouroboros.tools.review_change.get_review_enforcement", lambda: "advisory")
    monkeypatch.setattr("ouroboros.deep_self_review._retrieving_task", lambda *a, **kw: (
        "Review", {"memory": {"inlined": 0, "total": 0, "dispositions": {}}, "bible_chars": 8, "required_sources": [], "governance_manifest": []},
    ))
    monkeypatch.setattr("ouroboros.deep_self_review._api_route_model", lambda row: ("", row.target_id))
    exec_rows = []
    monkeypatch.setattr("ouroboros.reviewer_slot_config.record_reviewer_slot_executions", lambda _surface, actors, _slots: exec_rows.extend(actors))

    class FirstSendFailedLLM:
        def chat(self, **kwargs):
            try:
                _copilot_responses_to_chat_completion(
                    {"id": "resp_err", "status": "failed", "error": {"code": "server_error", "message": "upstream overloaded"}, "output": []},
                    "gpt-6.2-sol",
                )
            except Exception as exc:
                exc.ledger_attempt_ids = ["att-first-err"]
                exc.physical_attempt_capture = SimpleNamespace(state="settled", attempt_id="att-first-err")
                raise

    ctx = SimpleNamespace(repo_dir=repo, drive_root=drive, task_id="t-first-err", root_task_id="t-first-err", emit_progress_fn=lambda _t: None)
    out = run_system_review(ctx, reviewer="consultant-2", llm=FirstSendFailedLLM())
    assert not out["report_delivered"]
    assert "upstream overloaded" in out["report"]
    assert out["usage"]["failure_code"] == "server_error"
    assert out["usage"]["ledger_attempt_ids"] == ["att-first-err"]
    assert out["rows"][0]["failure_code"] == "server_error"
    assert "upstream overloaded" in out["rows"][0]["reported_cause"]
    assert exec_rows and exec_rows[0].failure_code == "server_error"

    class PacketRejectedLLM:
        def chat(self, **kwargs):
            _copilot_responses_to_chat_completion(
                {"id": "resp_cf", "status": "incomplete", "incomplete_details": {"reason": "content_filter"}, "output": []},
                "gpt-6.2-sol",
            )

    req = ReviewRequest(surface="commit_gate", goal="review", task_id="t-pkt-rej", messages=[{"role": "user", "content": "Review"}], no_proxy=True)
    pkt_slot = ReviewSlot(slot_id="consultant-2", model="openai-compatible::gpt-6.2-sol", route=ReviewRouteKind.API_CHAT, subagent_id="consultant-2", native_retrieval_override=False)
    pkt_run = ReviewCoordinator(llm=PacketRejectedLLM(), drive_root=drive).run(req, [pkt_slot])
    assert pkt_run.actors[0]["status"] == "error"
    assert pkt_run.actors[0]["failure_code"] == "content_filter"
    assert "finish_reason=content_filter" in pkt_run.actors[0]["reported_cause"]


def test_packet_seat_returned_provider_error_and_error_finish_never_pass_or_blind_retry(tmp_path):
    calls_partial = []

    class PartialCleanErrorPacketLLM:
        def chat(self, **kwargs):
            calls_partial.append(kwargs)
            return {"content": '{"change": [], "change_clean": true, "coupling": []}'}, {
                "provider_error": {"kind": "provider_error", "code": "upstream_abort", "message": "truncated"}
            }

    req = ReviewRequest(surface="commit_gate", goal="review", task_id="t-pkt-err", messages=[{"role": "user", "content": "Review"}], no_proxy=True)
    slot = ReviewSlot(slot_id="review-1", model="openai-compatible::claude-opus-5.5", route=ReviewRouteKind.API_CHAT, subagent_id="review-1", native_retrieval_override=False)
    run1 = ReviewCoordinator(llm=PartialCleanErrorPacketLLM(), drive_root=tmp_path).run(req, [slot])
    assert len(calls_partial) == 1
    assert run1.actors[0]["status"] == "empty"
    assert run1.actors[0]["raw_text"] == ""
    assert run1.actors[0]["failure_code"] == "upstream_abort"

    calls_finish_err = []

    class EmptyFinishErrorPacketLLM:
        def chat(self, **kwargs):
            calls_finish_err.append(kwargs)
            return {"content": None}, {"response_finish_reason": "error"}

    run2 = ReviewCoordinator(llm=EmptyFinishErrorPacketLLM(), drive_root=tmp_path).run(req, [slot])
    assert len(calls_finish_err) == 1
    assert run2.actors[0]["status"] == "empty"
    assert run2.actors[0]["failure_code"] == "finish_reason_error"

    calls_partial_transient = []

    class PartialTransientPacketLLM:
        def chat(self, **kwargs):
            calls_partial_transient.append(kwargs)
            return {"content": "partial findings"}, {
                "response_finish_reason": "error",
                "provider_error": {"kind": "provider_transient", "code": "502", "message": "bad gateway"},
            }

    run3 = ReviewCoordinator(llm=PartialTransientPacketLLM(), drive_root=tmp_path).run(req, [slot])
    assert len(calls_partial_transient) == 1, "a terminal error after partial work is never replayed"
    assert run3.actors[0]["raw_text"] == ""


def test_every_copilot_rejection_carries_a_default_typed_cause():
    from ouroboros.copilot_responses import CopilotRejectedResponse
    from ouroboros.review_records import empty_response_failure_facts

    exc = CopilotRejectedResponse({"status": "completed", "output": "not-a-list"}, "malformed Responses output")
    facts = empty_response_failure_facts(exc.terminal_facts)
    assert facts["failure_code"] == "responses_rejected"
    assert "malformed Responses output" in facts["reported_cause"]


def test_completed_responses_refusal_records_refusal_not_content_filter():
    from ouroboros.copilot_responses import CopilotRejectedResponse, _copilot_responses_to_chat_completion
    from ouroboros.review_records import empty_response_failure_facts

    with pytest.raises(CopilotRejectedResponse) as caught:
        _copilot_responses_to_chat_completion(
            {"id": "resp_ref", "status": "completed", "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "Policy block"}]}]},
            "gpt-6.2-sol",
        )
    assert "response_finish_reason" not in caught.value.terminal_facts
    assert caught.value.terminal_facts["response_refusal"] == "Policy block"
    facts = empty_response_failure_facts(caught.value.terminal_facts)
    assert facts["failure_code"] == "refusal"
    assert "Policy block" in facts["reported_cause"]


def test_total_window_local_route_uses_local_output_cap_for_pressure_and_400(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    drive = tmp_path / "drive"
    repo.mkdir()
    drive.mkdir()
    (repo / "src.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr("ouroboros.llm_local.local_context_limits", lambda max_tokens: (32_000, min(max_tokens, 8_000)))
    w_local = ReviewerWindow(
        32_000, "confirmed", False, "2026-12-15T03:00:00Z", "local-model",
        window_record=WindowRecord(route_fp="loc", total=WindowLimit(32_000, "total", "local"), reserve=100_000),
    )
    monkeypatch.setattr("ouroboros.reviewer_window.resolve_reviewer_window", lambda *a, **kw: w_local)
    calls = []

    class LocalPressureThen400LLM:
        def chat(self, **kwargs):
            calls.append(copy.deepcopy(kwargs))
            if len(calls) == 1:
                return {"tool_calls": [_tool_call("read_file", {"path": "src.py"}, "r1")]}, {"prompt_tokens": 22_000}
            if len(calls) == 2:
                return {"tool_calls": [_tool_call("read_file", {"path": "src.py"}, "r2")]}, {"prompt_tokens": 25_000}
            err = openai.BadRequestError(
                "Error code: 400 - prompt too long",
                body={"error": {"code": "invalid_request_body", "message": "prompt too long"}},
                response=httpx.Response(400, request=httpx.Request("POST", "http://127.0.0.1:8080/v1/chat/completions")),
            )
            err.physical_attempt_capture = SimpleNamespace(state="unresolved", attempt_id="att-loc-400", provider_status_code=400)
            raise err

    req = ReviewRequest(
        surface="multi_model_review", goal="review", task_id="t-loc",
        session_root=str(repo), session_task="Review.",
        policy={"output_contract": REVIEW_TWO_PART_OBJECT_CONTRACT, "parts": ["change", "coupling"]},
        no_proxy=True,
    )
    slot = ReviewSlot(
        slot_id="review-1", model="local-model", max_tokens=100_000,
        route=ReviewRouteKind.API_CHAT, subagent_id="review-1", native_retrieval_override=True, use_local=True,
    )
    run = ReviewCoordinator(llm=LocalPressureThen400LLM(), drive_root=drive).run(req, [slot])
    assert len(calls) == 3
    tail_msg = str(calls[1]["messages"][-1]["content"])
    assert "[CONTEXT_FACTS]" in tail_msg and "declared_usable_input=24,000" in tail_msg and "output_allowance=8,000" in tail_msg
    assert "25,000 prompt_tokens" in run.actors[0]["reported_cause"] and "24,000" in run.actors[0]["reported_cause"]
