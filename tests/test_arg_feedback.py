"""A filled optional argument that asks for nothing is not a refusal.

Models may fill every key of a tool schema. These tests pin, through the REAL registry,
that such a value takes the omitted path with one disclosure line, and that a
genuine argument mistake is refused once, typed, naming the value it received.
"""
import queue

import json
import pytest

from ouroboros.contracts.task_constraint import TaskConstraint
from ouroboros.loop_tool_execution import StatefulToolExecutor, handle_tool_calls
from ouroboros.owner_wait import direct_owner_wait
from ouroboros.task_results import load_task_result
from ouroboros.tools import tool_resolution
from ouroboros.tools.arg_feedback import (
    arg_name_hints,
    arg_name_relation,
    argument_refusal,
    ignored_argument_note,
    missing_public_params,
    shown_arg_name,
)
from ouroboros.tools.registry import ToolContext, ToolEntry, ToolRegistry


def _registry(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    ctx = ToolContext(repo_dir=repo, drive_root=tmp_path, task_id="root-task",
                      is_direct_chat=True, current_chat_id=1, event_queue=queue.Queue())
    ctx.owner_wait_callback = direct_owner_wait
    registry = ToolRegistry(repo_dir=repo, drive_root=tmp_path)
    registry.set_context(ctx)
    return registry, ctx


def test_helpers_name_the_field_the_value_and_the_repair(tmp_path):
    assert ignored_argument_note("timezone", "UTC", "run_at carries its own offset") == (
        "timezone='UTC' ignored: run_at carries its own offset")
    _registry_unused, ctx = _registry(tmp_path)
    text = argument_refusal(ctx, "DEMO_INVALID", ["a=1 must be 2.", "b is missing"],
                            effect="Nothing was recorded.")
    assert text == "⚠️ DEMO_INVALID: a=1 must be 2; b is missing. Nothing was recorded."


@pytest.mark.parametrize("reflex", [0, 1])
def test_escalate_ignores_a_wait_bound_on_a_quiz_that_does_not_wait(tmp_path, reflex):
    """The live loop: `max_wait_minutes` 0 or 1 beside `wait_for_answer=false` and a real
    assumption was refused eight times in one day. The quiz is sent; the receipt says
    the bound was ignored; the ignored bound is never persisted with the quiz."""
    registry, ctx = _registry(tmp_path)
    result = registry.execute_result("escalate", {
        "question": "Which theme?", "options": ["Light", "Dark"], "stake": "",
        "assumption": "Light meanwhile", "wait_for_answer": False, "max_wait_minutes": reflex,
    })
    assert result.status == "ok" and result.text.startswith("OK: quiz ")
    assert "max_wait_minutes ignored: it applies only to wait_for_answer=true" in result.text
    quiz_id = ctx.event_queue.get_nowait()["quiz_id"]
    block = load_task_result(tmp_path, "root-task")["owner_quiz"][quiz_id]
    assert "max_wait_minutes" not in block


def test_escalate_refuses_a_bound_that_cannot_hold_and_names_the_repair(tmp_path, monkeypatch):
    """A REQUIRED wait keeps the refusal: `0` and a bound past the task's own ceiling both
    ask for something the wait cannot serve, so each is one typed refusal that names the
    repair. The tolerant path is the OPTIONAL question above, not a silent reinterpretation."""
    monkeypatch.setenv("OUROBOROS_TASK_ABS_CEILING_SEC", "21600")  # 360 minutes
    registry, ctx = _registry(tmp_path)
    for asks_for_nothing in (0, 100000):
        refused = registry.execute_result("escalate", {
            "question": "Continue?", "options": ["Yes", "No"],
            "wait_for_answer": True, "max_wait_minutes": asks_for_nothing})
        assert refused.status == "error" and refused.code == "TOOL_ARG_ERROR"
        assert refused.text.startswith("⚠️ QUIZ_WAIT_BOUND_INVALID")
        assert "omit it for an unbounded wait" in refused.text  # the repair, not just the rule
        assert refused.text.endswith("The quiz was not sent.")
    assert not getattr(ctx, "_owner_wait_max_minutes", None) and ctx.event_queue.empty()


@pytest.mark.parametrize("ceiling,budget,limit", [
    ("21600", None, 360), ("21600", 0, 360), ("21600", 50000, 360), ("21600", 1800, 30), (None, 1800, 30)])
def test_escalate_caps_a_required_wait_by_the_task_execution_limit(tmp_path, monkeypatch, ceiling, budget, limit):
    """#939: an owner wait counts as execution, so an explicit task budget narrower than the
    global ceiling ends the task first. Absent or zero adds no bound: the ceiling decides."""
    if ceiling is None:
        monkeypatch.delenv("OUROBOROS_TASK_ABS_CEILING_SEC", raising=False)
    else:
        monkeypatch.setenv("OUROBOROS_TASK_ABS_CEILING_SEC", ceiling)
    registry, ctx = _registry(tmp_path)
    ctx.task_metadata = {} if budget is None else {"execution_timeout_sec": budget}
    ask = {"question": "Continue?", "options": ["Yes", "No"], "wait_for_answer": True}
    refused = registry.execute_result("escalate", {**ask, "max_wait_minutes": limit + 1})
    assert refused.code == "TOOL_ARG_ERROR" and f"at most {limit} (the task's execution time limit)" in refused.text
    assert ctx.event_queue.empty()
    accepted = registry.execute_result("escalate", {**ask, "max_wait_minutes": limit})
    assert accepted.status == "ok" and f"waits up to {limit} minutes" in accepted.text


@pytest.mark.parametrize("budget", [0.5, 30, 59.999])
def test_escalate_subminute_budget_refuses_a_whole_minute_but_keeps_unbounded_wait(tmp_path, monkeypatch, budget):
    monkeypatch.setenv("OUROBOROS_TASK_ABS_CEILING_SEC", "unlimited")
    registry, ctx = _registry(tmp_path)
    ctx.task_metadata = {"execution_timeout_sec": budget}
    ask = {"question": "Continue?", "options": ["Yes", "No"], "wait_for_answer": True}
    refused = registry.execute_result("escalate", {**ask, "max_wait_minutes": 1})
    assert refused.code == "TOOL_ARG_ERROR" and "shorter than one minute" in refused.text
    assert ctx.event_queue.empty()
    assert registry.execute_result("escalate", ask).status == "ok"


def test_escalate_genuine_argument_mistake_is_one_typed_refusal(tmp_path):
    registry, ctx = _registry(tmp_path)
    result = registry.execute_result("escalate", {
        "question": "Continue?", "options": ["Yes", "No"], "wait_for_answer": True, "max_wait_minutes": -3})
    assert result.status == "error" and result.code == "TOOL_ARG_ERROR"
    assert result.text.startswith("⚠️ QUIZ_WAIT_BOUND_INVALID: max_wait_minutes must be ")
    assert result.text.endswith("The quiz was not sent.") and ctx.event_queue.empty()


def test_a_blocked_link_stays_a_policy_denial_and_a_malformed_one_an_argument_fault(tmp_path):
    registry, _ctx = _registry(tmp_path)
    blocked = registry.execute_result("send_links", {"links": [{"label": "x", "url": "javascript:alert(1)"}]})
    assert blocked.status == "blocked" and blocked.text.startswith("⚠️ SEND_LINKS_URL_BLOCKED")
    assert blocked.text.endswith("No links were sent.")
    malformed = registry.execute_result("send_links", {"links": "nope"})
    assert malformed.status == "error" and malformed.text.startswith("⚠️ SEND_LINKS_")


# --- a slipped argument NAME (pure helper unit tests; #4575) ----------------


@pytest.mark.parametrize("sent,name,related", [
    ("paths", "path", True),
    ("coun", "count", True),
    ("start_lien", "start_line", True),
    ("Start-Line", "start_line", True),
    ("max lines", "max_lines", True),
    ("Path", "path", True),
    ("path\u200b", "path", True),
    ("date", "data", False),
    ("max_entry", "max_entries", False),
    ("start", "start_line", False),
    ("sane", "start_line", False),
    ("start-lin", "start_line", False),
    ("\u212aind", "kind", False),  # the Kelvin sign lowercases to "k": only ASCII is folded
])
def test_only_one_spelling_slip_relates_two_names(sent, name, related):
    assert arg_name_relation(sent, name) is related


def test_shown_arg_name_filters_private_control_overlong_and_escapes_single_invisible_mark():
    public = ("path", "start_line", "count", "answer")
    assert shown_arg_name("start_lien", public) == "start_lien"
    assert shown_arg_name("path\\u200b", public) == "path\\\\u200b"
    assert shown_arg_name("path\u200b", public) == "path\\u200b"
    assert shown_arg_name("_private", public) == ""
    assert shown_arg_name("answer\n", public) == ""
    assert shown_arg_name("p\u0430th", public) == ""  # Cyrillic look-alike 'а'
    assert shown_arg_name("M" * 41, public) == ""
    assert shown_arg_name("", public) == ""


def test_arg_name_hints_require_unambiguous_unsupplied_non_vocabulary_destination():
    public = ("path", "start_line", "count", "answer")
    vocab = {"path", "start_line", "count", "answer", "patch", "model"}
    assert arg_name_hints(["start_lien"], public, supplied={"path"}, vocabulary=vocab) == [
        ("start_lien", "start_line")
    ]
    assert arg_name_hints(["Path"], public, supplied=(), vocabulary=vocab) == [("Path", "path")]
    # Already supplied destination gets no guess
    assert arg_name_hints(["start_lien"], public, supplied={"start_line"}, vocabulary=vocab) == []
    # Two keys claiming the same destination block each other, even if one cannot be echoed
    assert arg_name_hints(["answer`", "anser"], public, vocabulary=vocab) == []
    assert arg_name_hints(["answer`", "answer\n"], public, vocabulary=vocab) == []
    # Another tool's real parameter (exact or ASCII case variant) is not treated as a slip
    assert arg_name_hints(["patch"], public, vocabulary=vocab) == []
    assert arg_name_hints(["patCh"], public, vocabulary=vocab) == []
    # Distinct unambiguous pairs keep both hints
    assert arg_name_hints(["coun", "start_lien"], public, vocabulary=vocab) == [
        ("coun", "count"),
        ("start_lien", "start_line"),
    ]
    # Escaped invisible mark stays distinct from literal backslash
    assert arg_name_hints(["path\u200b", "path\\u200b"], public, vocabulary=vocab) == [
        ("path\\u200b", "path"),
    ]


def test_missing_public_params_names_only_handler_required_fields_without_defaults():
    def strict(ctx, *, field, count=0, **kwargs):
        return (field, count, kwargs)

    def loose(ctx, **kwargs):
        return kwargs

    strict_schema = {
        "properties": {"field": {}, "count": {}, "extra": {}},
        "required": ["field", "count", "extra"],
    }
    loose_schema = {"properties": {"field": {}}, "required": ["field"]}
    assert missing_public_params(strict, strict_schema, {}) == ("field",)
    assert missing_public_params(strict, strict_schema, {"field": "ok"}) == ()
    assert missing_public_params(loose, loose_schema, {}) == ()


# --- a slipped argument NAME ------------------------------------------------

SENT_VALUE = "SENTINEL-VALUE-NOT-REPEATED"


def _inert_entry(name, handler, fields, required):
    parameters = {"type": "object", "properties": {field: {"type": "string"} for field in fields},
                  "required": list(required)}
    return ToolEntry(name, {"name": name, "description": "An inert probe.", "parameters": parameters}, handler)


def _inert_registry(tmp_path, monkeypatch, *entries):
    """The real registry plus extra tools whose handlers touch nothing."""
    import ouroboros.safety as safety

    monkeypatch.setattr(safety, "check_safety", lambda *_args, **_kwargs: (True, ""))
    registry, _ctx = _registry(tmp_path)
    for entry in entries:
        registry.register(entry)
    return registry


@pytest.fixture
def probe(tmp_path, monkeypatch):
    """One inert tool in the real registry, and the calls that reached it."""
    calls: list = []

    def handler(ctx, path, start_line=1, count=0, answer=None):
        calls.append((path, start_line, count))
        return "CALLED"

    entry = _inert_entry("probe_tool", handler, ("path", "start_line", "count", "answer"), ("path", "count"))
    return _inert_registry(tmp_path, monkeypatch, entry), calls


def _advertised(text):
    """The names a refusal lists as accepted, whatever their order."""
    return set(text.split("Accepted parameters: ", 1)[1].rstrip(".").split(", "))


def _catalog_refusal(registry, name, args):
    """Use the real public preparation path, never the real tool handler."""
    text = tool_resolution._prepare_public_builtin_args(
        registry._entries[name], dict(args), registry=registry)
    assert text.startswith("⚠️ TOOL_ARG_ERROR"), text
    return text


def test_the_loop_returns_the_hint_in_that_calls_tool_message_and_runs_only_the_corrected_call(probe, tmp_path):
    """The corrected call omits `count`, which the schema requires and the handler defaults: it still runs."""
    registry, calls = probe
    sent = {"slipped": {"path": "x", "start_lien": SENT_VALUE}, "corrected": {"path": "x", "start_line": 7}}
    (tmp_path / "logs").mkdir(exist_ok=True)
    executor = StatefulToolExecutor()
    messages = []
    for key, args in sent.items():
        refused = key == "slipped"
        call = {"id": key, "type": "function", "function": {"name": "probe_tool", "arguments": json.dumps(args)}}
        messages.append({"role": "assistant", "content": "", "tool_calls": [call]})
        errors = handle_tool_calls([call], registry, tmp_path / "logs", "root-task", executor, messages,
                                   {"tool_calls": []}, lambda _text: None)
        [reply] = [row for row in messages if row.get("role") == "tool" and row["tool_call_id"] == key]
        assert errors == int(refused), reply
        assert calls == ([] if refused else [("x", 7, 0)])
        if refused:
            assert "TOOL_ARG_ERROR" in reply["content"]
            assert "Did you mean 'start_line' for 'start_lien'?" in reply["content"]
            assert SENT_VALUE not in reply["content"]
        else:
            assert "CALLED" in reply["content"]


@pytest.mark.parametrize("sent,shown,meant", [
    ({"path": "x", "coun": SENT_VALUE}, "coun", "count"),
    ({"path": "x", "answerr": SENT_VALUE}, "answerr", "answer"),
    ({"path": "x", "start-line": SENT_VALUE}, "start-line", "start_line"),
    ({"Path": SENT_VALUE}, "Path", "path"),
    ({"path\u200b": SENT_VALUE}, "path\\u200b", "path"),  # one invisible mark, shown escaped
])
def test_one_clear_spelling_slip_is_asked_about_and_nothing_runs(probe, sent, shown, meant):
    registry, calls = probe
    result = registry.execute_result("probe_tool", sent)
    assert result.status == "error" and result.code == "TOOL_ARG_ERROR"
    assert f"unsupported argument(s): {shown}. Did you mean '{meant}' for '{shown}'? " in result.text
    assert SENT_VALUE not in result.text and "\u200b" not in result.text
    assert "missing required" not in result.text  # the field this reply renames a key to is not also forgotten
    assert calls == []


@pytest.mark.parametrize("sent", [
    {"path": "x", "total": 1},  # a different word
    {"path": "x", "start_line": 1, "start_lien": 2},  # the meant name was already sent
    {"path": "x", "answer`": 1, "anser": 2},  # two keys claim one name
    {"path": "x", "answer`": 1, "answer\n": 2},  # a claimant that is never shown still claims
    {"p\u0430th": "x"},  # a look-alike letter gets neither a guess nor an echo
    {"path": "x", "answer\n": 1, "MARKER\u00e9key": 2, "_MARKERcarrier": 3, "M" * 41: 4},
])
def test_anything_less_than_one_clear_slip_gets_only_the_list(probe, sent):
    registry, calls = probe
    result = registry.execute_result("probe_tool", sent)
    assert result.status == "error" and result.code == "TOOL_ARG_ERROR"
    assert "Did you mean" not in result.text
    assert not [part for part in ("\n", "\u0430", "MARKER", "M" * 41) if part in result.text]
    assert _advertised(result.text) == {"path", "start_line", "count", "answer"}
    assert calls == []


@pytest.mark.parametrize("tool,key", [("schedule_subagent", "model"), ("edit_text", "patch"), ("apply_patch", "path")])
def test_another_tools_real_parameter_is_not_called_a_slip(tmp_path, tool, key):
    """Each key is one edit from a name of the called tool, and a parameter other built-ins declare."""
    registry, _ctx = _registry(tmp_path)
    text = _catalog_refusal(registry, tool, {key: "x"})
    assert f"unsupported argument(s): {key}." in text
    assert "Did you mean" not in text


def test_every_claimant_blocks_another_keys_guess_and_distinct_pairs_keep_theirs(tmp_path):
    registry, _ctx = _registry(tmp_path)
    contested = _catalog_refusal(registry, "run_command", {"cmd": ["fixture-command"], "cd": "a", "cwwd": "b"})
    assert "Did you mean" not in contested
    lone = _catalog_refusal(registry, "run_command", {"cmd": ["fixture-command"], "cwwd": "b"})
    assert "Did you mean 'cwd' for 'cwwd'?" in lone
    pairs = _catalog_refusal(registry, "finish_task", {"action": "finish", "answer`": "A", "answer_sha256`": "B"})
    assert "Did you mean 'answer' for 'answer`'?" in pairs
    assert "Did you mean 'answer_sha256' for 'answer_sha256`'?" in pairs


@pytest.mark.parametrize("tool,call,rewritten,slipped,meant", [
    ("delegate_start", {"prompt": "x"}, {"root": "active_workspace"}, "rooot", "root"),
    ("run_command", {"cmd": ["fixture-command"]}, {"timeout": 5}, "timeout_sce", "timeout_sec"),
])
def test_a_name_the_call_sent_is_not_offered_back_after_normalization(
        tmp_path, tool, call, rewritten, slipped, meant):
    """Normalization drops the default `root` and reads the alias `timeout` as `timeout_sec`: both were sent."""
    registry, _ctx = _registry(tmp_path)
    both = _catalog_refusal(registry, tool, {**call, **rewritten, slipped: 5})
    assert f"unsupported argument(s): {slipped}." in both
    assert "Did you mean" not in both
    alone = _catalog_refusal(registry, tool, {**call, slipped: 5})
    assert f"Did you mean '{meant}' for '{slipped}'?" in alone


@pytest.mark.parametrize("child", [False, True])
def test_the_refusal_speaks_only_the_names_this_caller_is_shown(tmp_path, child):
    registry, ctx = _registry(tmp_path)
    if child:
        ctx.task_constraint = TaskConstraint(mode="local_readonly_subagent")
    shown = set(registry.get_schema_by_name("finish_task")["function"]["parameters"]["properties"])
    assert ("pending_review" in shown) is not child
    text = _catalog_refusal(registry, "finish_task", {"action": "finish", "pending_reveiw": "wait"})
    assert _advertised(text) == shown
    assert ("Did you mean 'pending_review' for 'pending_reveiw'?" in text) is not child
    assert ("pending_review" in text) is not child


def test_a_forgotten_required_field_is_named_beside_kwargs_and_pure_kwargs_still_runs(tmp_path, monkeypatch):
    ran: list = []

    def strict(ctx, *, field, count=0, **kwargs):
        ran.append("strict")
        return "CALLED"

    def loose(ctx, **kwargs):
        ran.append("loose")
        return "CALLED"

    fields = ("field", "count", "extra")
    registry = _inert_registry(tmp_path, monkeypatch, _inert_entry("probe_strict", strict, fields, fields),
                               _inert_entry("probe_loose", loose, ("field",), ("field",)))
    for tool, field in (("run_command", "cmd"), ("query_code", "op"), ("probe_strict", "field")):
        text = _catalog_refusal(registry, tool, {})
        assert f"missing required argument(s): {field}. " in text
    assert ran == []
    assert registry.execute_result("probe_loose", {}).text == "CALLED" and ran == ["loose"]


def test_an_unknown_key_and_a_forgotten_field_are_named_together_but_not_one_it_renames(probe):
    registry, calls = probe
    both = registry.execute_result("probe_tool", {"total": 1})
    assert "unsupported argument(s): total. missing required argument(s): path. Accepted parameters: " in both.text
    renamed = registry.execute_result("probe_tool", {"Path": "x", "total": 1})
    assert "Did you mean 'path' for 'Path'? " in renamed.text and "missing" not in renamed.text
    assert calls == []


@pytest.mark.parametrize("key,slip", [("Path", True), ("patCh", False)])
def test_a_case_variant_of_another_tools_word_is_that_word_and_not_a_slip(tmp_path, key, slip):
    """`patCh` is one letter from read_file's `path` but spells apply_patch's `patch`: its sender meant that word.
    `Path` folds to `path` itself, whose own name never counts against it, so it stays a slip."""
    registry, _ctx = _registry(tmp_path)
    text = _catalog_refusal(registry, "read_file", {key: "x"})
    assert (f"Did you mean 'path' for '{key}'? " in text) is slip
    assert ("missing required argument(s): path. " in text) is not slip  # a renamed field is not also forgotten


def test_an_ascii_backslash_and_an_escaped_mark_have_distinct_spellings(tmp_path):
    registry, _ctx = _registry(tmp_path)
    text = _catalog_refusal(registry, "read_file", {"path\u200b": 1, "path\\u200b": 2})
    assert "unsupported argument(s): path\\\\u200b, path\\u200b. " in text
    assert "Did you mean 'path' for 'path\\u200b'? " in text and text.count("Did you mean") == 1


@pytest.mark.parametrize("tool,call", [
    ("run_command", {"cmd": ["fixture-command"]}), ("run_script", {"script": "fixture"}),
    ("start_service", {"cmd": ["fixture-command"]}),
])
def test_the_root_note_does_not_choose_between_two_sources_for_the_directory(tmp_path, tool, call):
    """An additional cwd or a competing key leaves the directory choice to the caller."""
    registry, _ctx = _registry(tmp_path)
    alone = _catalog_refusal(registry, tool, {**call, "root": "system_repo"})
    assert alone.endswith(" Use cwd=system_repo or cwd=system_repo/subdir, not root.")
    sent = _catalog_refusal(registry, tool, {**call, "cwd": "sub", "root": "system_repo"})
    slipped = _catalog_refusal(registry, tool, {**call, "cwwd": "sub", "root": "system_repo"})
    for text in (sent, slipped):
        assert text.endswith(" Choose the working directory with cwd, not root.")
        assert "system_repo" not in text and "Did you mean" not in text
    lone = _catalog_refusal(registry, tool, {**call, "cwwd": "sub"})
    assert "Did you mean 'cwd' for 'cwwd'? " in lone
