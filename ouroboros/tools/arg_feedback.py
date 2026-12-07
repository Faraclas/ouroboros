"""What a tool says about an argument it did not obey (DEVELOPMENT "LLM-first affordances").

Models may fill optional keys (OpenAI's Responses API tries strict mode when a
function tool leaves `strict` unset, so the OpenRouter lane sends `strict: false`). A value
that asks for nothing takes the omitted path and the result says so in one line; a
value that asks for something the call cannot serve is refused ONCE, typed, naming
the field, the value received and the repair — a refusal that only restates the
rule is retried unchanged.
"""

from __future__ import annotations

import collections
import inspect
import unicodedata
from typing import Any, Collection, Iterable

from ouroboros.tools.tool_result import (
    ToolResult, _publish_tool_result, _published_tool_result, _replace_tool_result,
)


def ignored_argument_note(name: str, value: Any, why: str) -> str:
    """One result line for an argument that took the omitted path."""
    return f"{name}={value!r} ignored: {why}"


def with_argument_notes(ctx: Any, result: str, notes: list[str]) -> str:
    """Keep an inner producer's typed outcome when disclosing omitted arguments."""
    if not notes:
        return result
    text = result + "\n" + "\n".join(notes)
    prior = _published_tool_result(ctx, None)
    if isinstance(prior, ToolResult) and prior.text == result:
        return _publish_tool_result(ctx, _replace_tool_result(prior, text=text))
    return text


def payload_item_feedback(
    ctx: Any, items: Any, properties: dict, *, item_label: str, options: dict,
) -> tuple[str, list[str]]:
    """Validate file/edit payloads before writes; harmless extras take omission.

    The item schema owns the consumed keys. Other keys cannot override the call:
    empty values and repeats of call-wide options are disclosed, requested changes
    are refused together so no sibling is written under an unintended contract.
    """
    problems, notes = [], []
    if not isinstance(items, list):
        problems.append(f"{item_label} payload={items!r}: use an array of objects")
    else:
        for idx, item in enumerate(items, 1):
            name = f"{item_label} {idx}"
            if not isinstance(item, dict):
                problems.append(f"{name}={item!r}: not an object; use an object with {', '.join(properties)}")
                continue
            for key, value in item.items():
                if key in properties:
                    continue
                repeated = key in options and type(value) is type(options[key]) and value == options[key]
                empty = value is None or value == "" or value == [] or value == {}
                if repeated or empty:
                    notes.append(ignored_argument_note(
                        f"{name}.{key}", value,
                        "same as the call-wide option" if repeated else "empty optional value",
                    ))
                else:
                    repair = (f"set {key}={value!r} on a separate call" if key in options
                              else f"remove {key}; item fields are {', '.join(properties)}")
                    problems.append(f"{name}.{key}={value!r}: cannot override this call; {repair}")
    refusal = argument_refusal(ctx, "TOOL_ARG_ERROR", problems, effect="Nothing was written.") if problems else ""
    return refusal, notes


def argument_refusal(
    ctx: Any, identifier: str, problems: Iterable[str], *, effect: str = "",
) -> str:
    """Publish one typed refusal naming every violated constraint (the W2 shape).

    ``identifier`` stays the first-line marker so each domain keeps its own code
    in the text; the typed ``TOOL_ARG_ERROR`` is what status and outcome readers
    read. ``effect`` states what the refused call did NOT do.
    """
    text = f"⚠️ {identifier}: " + "; ".join(str(item).rstrip(". ") for item in problems) + "."
    if effect:
        text += f" {effect}"
    return _publish_tool_result(ctx, ToolResult(status="error", code="TOOL_ARG_ERROR", text=text))


# --- a slipped argument NAME ------------------------------------------------

# A refused key is repeated only where that helps and stays safe; values never are.
ARG_NAME_ECHO_MAX = 40


def _one_character_apart(longer: str, shorter: str) -> bool:
    """Whether ``longer`` is ``shorter`` with exactly one character added."""
    for index in range(len(longer)):
        if longer[:index] + longer[index + 1:] == shorter:
            return True
    return False


def _folded_arg_name(name: str) -> str:
    """An ASCII parameter name with its case and word separator set aside."""
    return name.lower().replace("-", "_").replace(" ", "_")


def arg_name_relation(rejected: str, candidate: str) -> bool:
    """Whether one parameter NAME is a plausible single slip of the other.

    A slip is ONE edit of the same name (a single extra character, a single
    dropped character, or two neighbouring characters swapped), or the same
    ASCII name in another case or with ``-``/space for ``_``. Nothing else
    counts. A prefix, a subsequence, a substitution or a different word
    (``date``/``data``) names a DIFFERENT parameter, and offering one for
    the other would be a false repair. Real words one edit apart still match
    here; ``arg_name_hints`` decides which may be offered.
    """
    if abs(len(rejected) - len(candidate)) > 1 or not rejected or not candidate or rejected == candidate:
        return False
    if len(rejected) == len(candidate) + 1:
        return _one_character_apart(rejected, candidate)
    if len(candidate) == len(rejected) + 1:
        return _one_character_apart(candidate, rejected)
    if len(rejected) == len(candidate):
        if rejected.isascii() and _folded_arg_name(rejected) == _folded_arg_name(candidate):
            return True
        diffs = [i for i, (a, b) in enumerate(zip(rejected, candidate)) if a != b]
        if len(diffs) == 2 and diffs[1] == diffs[0] + 1:
            i = diffs[0]
            if rejected[i] == candidate[i + 1] and rejected[i + 1] == candidate[i]:
                return True
    return False


def arg_name_hints(
    rejected: Iterable[str], public: Collection[str], *,
    supplied: Collection[str] = (), vocabulary: Collection[str] = (),
) -> list[tuple[str, str]]:
    """``(refused key as shown, parameter)`` for each key with ONE intended destination.

    EVERY refused key first claims every ``public`` name it could be a slip of,
    whether or not it may be shown or guessed, so an ambiguous key still blocks
    the others. A hint then needs one destination that no other key claims and
    that the call did not send (``supplied``: the extra key is something else).
    A key some built-in declares (``vocabulary``), as spelled or as an ASCII case/separator
    variant of a word other than its own destination, is a word the model meant, not
    a slip. Anything less yields nothing: the choice belongs to the model.
    """
    claims = {name: [param for param in public if arg_name_relation(name, param)] for name in sorted(rejected)}
    claimants = collections.Counter(param for found in claims.values() for param in found)
    hints: list[tuple[str, str]] = []
    for name, found in claims.items():
        if len(found) != 1 or claimants[found[0]] != 1 or found[0] in supplied or name in vocabulary:
            continue
        if name.isascii():
            folded = _folded_arg_name(name)
            if any(word != found[0] and word.isascii() and _folded_arg_name(word) == folded for word in vocabulary):
                continue  # another built-in's word is also plausible
        if shown := shown_arg_name(name, public):
            hints.append((shown, found[0]))
    return hints


def shown_arg_name(name: str, public: Collection[str]) -> str:
    """How a refusal may repeat a refused key; ``""`` when it must not.

    A short printable ASCII key is shown with literal backslashes doubled. A
    short key that is one ``public`` name plus ONE invisible format or
    space character is shown escaped, so its sender can see that character. A
    private ``_`` key, a control character, any other non-ASCII text (look-alike
    letters included) and an overlong key are never repeated.
    """
    if not 0 < len(name) <= ARG_NAME_ECHO_MAX or name.startswith("_"):
        return ""
    if name.isascii():
        return name.replace("\\", "\\\\") if name.isprintable() else ""
    odd = [index for index, char in enumerate(name) if not char.isascii()]
    if len(odd) != 1 or unicodedata.category(name[odd[0]]) not in ("Cf", "Zs"):
        return ""
    if name[:odd[0]] + name[odd[0] + 1:] not in public:
        return ""
    return name.encode("unicode_escape").decode("ascii")


def missing_public_params(handler: Any, parameters: Any, args: dict[str, Any]) -> tuple[str, ...]:
    """Shown REQUIRED fields absent from an already-refused call.

    A field counts only when the shown ``parameters`` require it AND the
    handler declares it by name with no default: a handler that supplies its
    own default is not missing anything. ``**kwargs`` beside it changes
    nothing, and a field only ``**kwargs`` would take is the handler's own to
    require. Naming never refuses: an unknown key or a failed bind already did.
    """
    try:
        properties = parameters.get("properties")
        required = parameters.get("required")
        if not isinstance(properties, dict) or not isinstance(required, list):
            return ()
        signature = inspect.signature(handler)
    except (AttributeError, TypeError, ValueError):
        return ()
    declared = signature.parameters
    positional = [p for p in declared.values() if p.kind in (
        inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    filled = positional[0].name if positional else ""   # the ctx slot, filled by the caller
    missing: list[str] = []
    for name in required:
        name = str(name)
        if name not in properties or name.startswith("_") or name in args:
            continue
        parameter = declared.get(name)
        if parameter is None or parameter.default is not inspect.Parameter.empty:
            continue
        if name == filled:
            continue     # the caller fills this slot itself, not the model
        if parameter.kind not in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                  inspect.Parameter.KEYWORD_ONLY):
            continue     # a name the call cannot pass by keyword
        missing.append(name)
    return tuple(missing)
