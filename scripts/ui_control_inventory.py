"""Generated inventory of FIXED control text in the web UI (docs/DESIGN.md "References and actions").

Design drift in this UI happens at the level of owner INTENTS, not tokens: one intent
("take me to that Project") was once drawn six ways, and every copy truthfully "reused a
shared primitive". No per-diff check can see that, because the siblings of a new control
are not in the diff. This inventory puts them there: it is SORTED BY TEXT, so a new
`Retry` lands in the same hunk as the `Retry` rows that already exist, with their classes
and files beside it.

It is review evidence, never a gate on wording: the only red is staleness
(``tests/test_generated_inventories.py``). Extraction is a plain scan of source text for
countable facts — a ``<button>`` or ``<summary>`` literal whose text is fixed (including ``tr``
fallbacks), a created ``button`` or ``summary`` (via ``document`` or a document alias such as
``ownerDocument``) with a literal or ``tr``/``tx`` ``textContent``, the fixed accessible name of
an icon-only button, a module's own template or DOM button factory (and generic DOM element helper
called with ``'button'`` or ``'summary'``) called with a fixed or ``tr``/``tx`` label, and every
``ouro:*`` CustomEvent with the modules that raise it. Interpolated text is counted, not listed;
it never judges what a control means.
"""
from __future__ import annotations

import html
import pathlib
import re
from collections import Counter

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
UI_CONTROLS_OUT = REPO_ROOT / "docs" / "inventories" / "UI_CONTROL_TEXT_INVENTORY.md"

# A `>` inside a `${…}` expression of an attribute (`${rows.length >= MAX ? 'disabled' : ''}`) is not the tag's end.
_BUTTON = re.compile(r"<(?:button|summary)\b((?:\$\{[^}]*\}|[^>])*)>(.*?)</(?:button|summary)>", re.S)
_ATTR = {name: re.compile(name + r'="([^"]*)"') for name in ("class", "aria-label", "title")}
# Literal tr fallbacks are fixed host words even though the language is selected at runtime.
_TRANSLATED = re.compile(
    r"\$\{(?:escapeHtml\()?tr\(\s*(['\"])(?:\\.|(?!\1).)+\1\s*,\s*(['\"])((?:\\.|(?!\2).)+)\2\s*\)\)?\}",
    re.S,
)
_TAG = re.compile(r"<[^>]+>", re.S)
_CREATED = re.compile(
    r"(?<![.\w])(?:(?:const|let)\s+)?(\w+)\s*(?<![=!<>])=(?!=)\s*(?:[^;\n=]*\|\|\s*)?"
    r"(?:[\w$?.]+\.)*createElement\(\s*(['\"])(button|summary)\2\s*\)"
)
_EVENT = re.compile(r"new CustomEvent\(\s*['\"`](ouro:[\w:.-]+)['\"`]")
_LITERAL = r"\s*=\s*(['\"])((?:\\.|(?!\1).)+)\1"
_WINDOW = 900  # characters after `createElement('button'|'summary')` in which its own text and class are set
# A module's own button factory: `const button = (label, data, tone = 'btn-default') => `<button … class="btn ${tone}"
# ${data}>${text(label)}</button>``. Its calls with a literal/tr label are that module's controls; the template is none.
_FACTORY = re.compile(r"(?:const|let)\s+(\w+)\s*=\s*\(([^()]*)\)\s*=>\s*`<button\b")
_ARROW_EXPR = re.compile(
    r"(?:const|let)\s+(\w+)\s*=\s*(?:\(([^()]*)\)|(\w+))\s*=>\s*(?!\{|`)(\w+)\("
)
_FUNC_BLOCK = re.compile(
    r"(?:function\s+(\w+)\s*\(([^()]*)\)|(?:const|let)\s+(\w+)\s*=\s*(?:\(([^()]*)\)|(\w+))\s*=>)\s*\{"
)
_TEXT_PARAM = re.compile(r"^\$\{(?:\w+\()?(\w+)\)?\}$")  # `${label}` or `${text(label)}`
_STRING = re.compile(r"^(['\"])((?:\\.|(?!\1).)*)\1$")
_STRING_PREFIX = re.compile(r"(['\"])((?:\\.|(?!\1).)*)\1")
_TR_CALL = re.compile(r"^tr\(\s*(['\"])(?:\\.|(?!\1).)+\1\s*,\s*(['\"])((?:\\.|(?!\2).)*)\2\s*\)$", re.S)
_TR_PREFIX = re.compile(r"tr\(\s*(['\"])(?:\\.|(?!\1).)+\1\s*,\s*(['\"])((?:\\.|(?!\2).)*)\2\s*\)", re.S)
_TX_CALL = re.compile(r"^tx\(\s*(['\"])((?:\\.|(?!\1).)*)\1\s*\)$", re.S)
_TX_PREFIX = re.compile(r"tx\(\s*(['\"])((?:\\.|(?!\1).)*)\1\s*\)", re.S)
_TEXT_PARAM_EXPR = re.compile(r"^(?:(\w+)|tr\(\s*[^,]+,\s*(\w+)\s*\)|tx\(\s*(\w+)\s*\))$", re.S)
_CREATE_DYNAMIC = re.compile(
    r"(?:(?:const|let)\s+)?(\w+)\s*=\s*(?:[\w$?.]+\.)*createElement\(\s*(\w+)\s*\)"
)
_BOOL_TERNARY = re.compile(r"\$\{\s*(\w+)\s*\?\s*(['\"])((?:\\.|(?!\2).)*)\2\s*:\s*(['\"])((?:\\.|(?!\4).)*)\4\s*\}")
_CONTINUES_EXPR = re.compile(r"\s*(?:\+|\?|\|\||&&)")


def _sources() -> list[pathlib.Path]:
    web = REPO_ROOT / "web"
    shell = [path for path in sorted(web.glob("*.js")) if not path.name.endswith((".min.js", ".config.js"))]
    return [*sorted((web / "modules").glob("*.js")), *shell, web / "index.html"]


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(_TAG.sub(" ", text))).strip()


def _classes(value: str) -> str:
    return re.sub(r"\$\{[^}]*\}", "…", value).strip() or "(no class)"


def _unescape(value: str) -> str:
    return re.sub(r"\\(['\"\\])", r"\1", value)


def _literal_string(expr: str) -> str | None:
    match = _STRING.match(expr.strip())
    return _unescape(match.group(2)) if match else None


def _fixed_text(expr: str) -> str | None:
    """Return the fixed host string of a literal or `tr`/`tx` expression, or None if computed."""
    stripped = expr.strip()
    if (lit := _literal_string(stripped)) is not None:
        return lit
    if match := _TR_CALL.match(stripped):
        return _unescape(match.group(3))
    if match := _TX_CALL.match(stripped):
        return _unescape(match.group(2))
    return None


def _block_end(text: str, open_brace: int) -> int | None:
    """Index right after the `}` matching the `{` at OPEN_BRACE, skipping strings and comments."""
    depth, quote, index, length = 0, "", open_brace, len(text)
    while index < length:
        char = text[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = ""
        elif char == "/" and index + 1 < length and text[index + 1] == "/":
            nl = text.find("\n", index + 2)
            index = length if nl == -1 else nl
        elif char == "/" and index + 1 < length and text[index + 1] == "*":
            end = text.find("*/", index + 2)
            if end == -1:
                return None
            index = end + 1
        elif char in "'\"`":
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return None


def _call_arguments(text: str, start: int) -> tuple[list[str], int]:
    """Top-level arguments of the call whose opening `(` ends at START, plus index right after `)`."""
    depth, quote, begin, args = 0, "", start, []
    index = start
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = ""
        elif char in "'\"`":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                return [*args, text[begin:index]], index + 1
            depth -= 1
        elif char == "," and depth == 0:
            args.append(text[begin:index])
            begin = index + 1
        index += 1
    return args, index


def _arguments(text: str, start: int) -> list[str]:
    """The top-level arguments of the call whose opening parenthesis ends at START."""
    return _call_arguments(text, start)[0]


def _parse_params(raw: str) -> list[tuple[str, str | None, bool | None]] | None:
    """Parse positional JS parameters into `(name, string_default, bool_default)` tuples."""
    if not raw.strip():
        return []
    parts, depth, quote, begin = [], 0, "", 0
    for index, char in enumerate(raw):
        if quote:
            if char == quote and raw[index - 1:index] != "\\":
                quote = ""
        elif char in "'\"`":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(raw[begin:index])
            begin = index + 1
    parts.append(raw[begin:])
    parsed = []
    for part in parts:
        match = re.match(r"^\s*(\w+)(?:\s*=\s*(.+))?\s*$", part, re.S)
        if not match:
            return None
        name, default = match.group(1), match.group(2)
        str_default = _literal_string(default) if default is not None else None
        bool_default = True if default and default.strip() == "true" else False if default and default.strip() == "false" else None
        parsed.append((name, str_default, bool_default))
    return parsed


def _rhs_expression(text: str, start: int) -> str:
    """Read an assignment RHS starting at START until `;`, newline, or `}` at top level."""
    depth, quote, index, length = 0, "", start, len(text)
    while index < length:
        char = text[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = ""
        elif char in "'\"`":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif depth == 0 and char in ";\n":
            break
        index += 1
    return text[start:index].strip()


def _text_param_name(expr: str, param_names: list[str]) -> str | None:
    match = _TEXT_PARAM_EXPR.match(expr.strip())
    if not match:
        return None
    name = match.group(1) or match.group(2) or match.group(3)
    return name if name in param_names else None


def _class_template(expr: str, param_names: list[str]) -> str:
    stripped = expr.strip()
    if (lit := _literal_string(stripped)) is not None:
        return lit
    if len(stripped) >= 2 and stripped[0] == "`" and stripped[-1] == "`":
        return stripped[1:-1]
    if stripped in param_names:
        return "${" + stripped + "}"
    return "…" if stripped else ""


def _resolve_classes(template: str, params: list[tuple[str, str | None, bool | None]], raw_args: list[str]) -> str:
    classes = template
    for index, (param, str_default, bool_default) in enumerate(params):
        raw = raw_args[index].strip() if index < len(raw_args) else None
        bound_str = _literal_string(raw) if raw is not None else str_default
        if bound_str is not None:
            classes = classes.replace("${" + param + "}", bound_str)
        bound_bool = True if raw == "true" else False if raw == "false" else (bool_default if raw is None else None)
        if bound_bool is not None:
            def _pick(m: re.Match[str], val: bool = bound_bool) -> str:
                return _unescape(m.group(3) if val else m.group(5)) if m.group(1) == param else m.group(0)
            classes = _BOOL_TERNARY.sub(_pick, classes)
    return _classes(classes)


def _window_for(text: str, pos: int, var: str) -> str:
    """Slice up to `_WINDOW` chars after POS, stopping before any reassignment of VAR itself."""
    window = text[pos: pos + _WINDOW]
    reassigned = re.search(rf"(?<![.\w])(?:(?:const|let)\s+)?{re.escape(var)}\s*(?<![=!<>])=(?!=)", window)
    return window[:reassigned.start()] if reassigned else window


def _assigned_text(window: str, var: str) -> str | None:
    """First fixed string or `tr`/`tx` assigned to `var.textContent` in WINDOW."""
    for assign in re.finditer(rf"\b{re.escape(var)}\.textContent\s*(?<![=!<>])=(?!=)\s*", window):
        pos = assign.end()
        if match := _STRING_PREFIX.match(window, pos):
            value, end = _unescape(match.group(2)), match.end()
        elif match := _TR_PREFIX.match(window, pos):
            value, end = _unescape(match.group(3)), match.end()
        elif match := _TX_PREFIX.match(window, pos):
            value, end = _unescape(match.group(2)), match.end()
        else:
            continue
        if _CONTINUES_EXPR.match(window, end):
            continue
        cleaned = _clean(value)
        if cleaned:
            return cleaned
    return None


def _assigned_classes(window: str, var: str) -> str:
    """Class value assigned to `var.className` in WINDOW (`…` if dynamic, `(no class)` if unset)."""
    escaped = re.escape(var)
    if match := re.search(rf"\b{escaped}\.className{_LITERAL}", window):
        return _classes(_unescape(match.group(2)))
    if re.search(rf"\b{escaped}\.className\s*(?<![=!<>])=(?!=)", window):
        return "…"
    return "(no class)"


def _function_blocks(text: str) -> list[tuple[str, list[tuple[str, str | None, bool | None]], str, tuple[int, int]]]:
    """Each `function f(...) { ... }` or `const f = (...) => { ... }` block with positional params."""
    blocks = []
    for match in _FUNC_BLOCK.finditer(text):
        name = match.group(1) or match.group(3)
        raw_params = match.group(2) if match.group(1) else (match.group(4) if match.group(4) is not None else match.group(5))
        params = _parse_params(raw_params or "")
        end = _block_end(text, match.end() - 1)
        if not name or not params or end is None:
            continue
        blocks.append((name, params, text[match.end(): end - 1], (match.start(), end)))
    return blocks


def _dom_element_helpers(
    blocks: list[tuple[str, list[tuple[str, str | None, bool | None]], str, tuple[int, int]]],
) -> list[tuple[str, list[tuple[str, str | None, bool | None]], int, int | None, int | None, tuple[int, int]]]:
    """Generic DOM element factories like `make(tag, cls = '', text)` calling `doc.createElement(tag)`."""
    helpers = []
    for name, params, body, span in blocks:
        names = [param[0] for param in params]
        created = _CREATE_DYNAMIC.search(body)
        if not created or created.group(2) not in names:
            continue
        var = re.escape(created.group(1))
        if not re.search(rf"\breturn\s+{var}\b", body):
            continue
        cls_match = re.search(rf"\b{var}\.className\s*=\s*(\w+)\b", body)
        txt_match = re.search(rf"\b{var}\.textContent\s*=\s*(\w+)\b", body)
        class_at = names.index(cls_match.group(1)) if cls_match and cls_match.group(1) in names else None
        text_at = names.index(txt_match.group(1)) if txt_match and txt_match.group(1) in names else None
        helpers.append((name, params, names.index(created.group(2)), class_at, text_at, span))
    return helpers


def _helper_button_factory(
    args: list[str],
    params: list[tuple[str, str | None, bool | None]],
    helper: tuple[str, list[tuple[str, str | None, bool | None]], int, int | None, int | None, tuple[int, int]],
) -> tuple[int, str] | None:
    """Return `(label_at, class_template)` if ARGS to HELPER build a button/summary from a param."""
    _h_name, h_params, h_tag_at, h_class_at, h_text_at, _h_span = helper
    if h_text_at is None:
        return None
    names = [param[0] for param in params]
    tag_arg = _literal_string(args[h_tag_at]) if h_tag_at < len(args) else None
    if tag_arg not in ("button", "summary") or h_text_at >= len(args):
        return None
    label_param = _text_param_name(args[h_text_at], names)
    if label_param is None:
        return None
    if h_class_at is not None and h_class_at < len(args):
        classes = _class_template(args[h_class_at], names)
    elif h_class_at is not None and h_params[h_class_at][1] is not None:
        classes = h_params[h_class_at][1] or ""
    else:
        classes = ""
    return names.index(label_param), classes


def _factories(
    text: str,
    blocks: list[tuple[str, list[tuple[str, str | None, bool | None]], str, tuple[int, int]]],
    helpers: list[tuple[str, list[tuple[str, str | None, bool | None]], int, int | None, int | None, tuple[int, int]]],
) -> list[tuple[str, list[tuple[str, str | None, bool | None]], int, str, tuple[int, int]]]:
    """Each template or DOM button factory: `(name, params, label_at, class_template, def_span)`."""
    found = []
    for match in _FACTORY.finditer(text):
        tag = _BUTTON.match(text, match.end() - len("<button"))
        params = _parse_params(match.group(2))
        text_param = _TEXT_PARAM.match(tag.group(2).strip()) if tag else None
        names = [param[0] for param in params] if params else []
        if tag is None or not params or text_param is None or text_param.group(1) not in names:
            continue
        classes = (_ATTR["class"].search(tag.group(1)) or [None, ""])[1]
        found.append((match.group(1), params, names.index(text_param.group(1)), classes, (match.start(), tag.end())))

    helper_by_name = {h[0]: h for h in helpers}
    for match in _ARROW_EXPR.finditer(text):
        callee = match.group(4)
        if callee not in helper_by_name:
            continue
        raw_params = match.group(2) if match.group(2) is not None else match.group(3)
        params = _parse_params(raw_params or "")
        if not params:
            continue
        args, call_end = _call_arguments(text, match.end())
        spec = _helper_button_factory(args, params, helper_by_name[callee])
        if spec is not None:
            found.append((match.group(1), params, spec[0], spec[1], (match.start(), call_end)))

    helper_spans = {span for *_, span in helpers}
    for name, params, body, span in blocks:
        if span in helper_spans:
            continue
        names = [param[0] for param in params]
        # Direct DOM button factory: `createElement('button'|'summary')` + `node.textContent = textParam` + `return node`
        created = _CREATED.search(body)
        if created:
            var = re.escape(created.group(1))
            txt_assign = re.search(rf"\b{var}\.textContent\s*(?<![=!<>])=(?!=)\s*", body)
            label_param = _text_param_name(_rhs_expression(body, txt_assign.end()), names) if txt_assign else None
            if label_param is not None and re.search(rf"\breturn\s+{var}\b", body):
                cls_assign = re.search(rf"\b{var}\.className\s*(?<![=!<>])=(?!=)\s*", body)
                classes = _class_template(_rhs_expression(body, cls_assign.end()), names) if cls_assign else ""
                found.append((name, params, names.index(label_param), classes, span))
                continue
        # Wrapper DOM button factory returning a generic element helper call with `'button'` or `'summary'`
        for helper in helpers:
            h_name = helper[0]
            matched = False
            for call in re.finditer(rf"(?<![\w.]){re.escape(h_name)}\(", body):
                prefix = body[max(0, call.start() - 40): call.start()]
                direct_return = re.search(r"\breturn\s*$", prefix) is not None
                assigned = re.search(r"(?:(?:const|let)\s+)?(\w+)\s*=\s*$", prefix)
                if not direct_return and not (assigned and re.search(rf"\breturn\s+{re.escape(assigned.group(1))}\b", body)):
                    continue
                args = _arguments(body, call.end())
                spec = _helper_button_factory(args, params, helper)
                if spec is None:
                    continue
                found.append((name, params, spec[0], spec[1], span))
                matched = True
                break
            if matched:
                break
    return found


def scan_controls(text: str) -> tuple[list[tuple[str, str]], int]:
    """``([(label, classes)], interpolated)`` for one source text."""
    rows: list[tuple[str, str]] = []
    interpolated = 0
    blocks = _function_blocks(text)
    helpers = _dom_element_helpers(blocks)
    factories = _factories(text, blocks, helpers)
    factory_spans = [span for *_, span in factories]
    helper_spans = [span for *_, span in helpers]

    for match in _BUTTON.finditer(text):
        if any(start <= match.start() < end for start, end in factory_spans):
            continue  # a factory's template: its calls are the controls
        attrs, inner = match.group(1), match.group(2)
        found = {name: (rx.search(attrs) or [None, ""])[1] for name, rx in _ATTR.items()}
        label = _clean(_TRANSLATED.sub(lambda m: _unescape(m[3]), inner))
        if not label:  # an icon-only control is named by its fixed accessible name
            spoken = found["aria-label"] or found["title"]
            label = f"[icon] {spoken}" if spoken else ""
        if not label or "${" in label:
            interpolated += 1
            continue
        rows.append((label, _classes(found["class"])))

    for match in _CREATED.finditer(text):
        if any(start <= match.start() < end for start, end in factory_spans):
            continue  # a DOM button factory's body: its calls are the controls
        var = match.group(1)
        window = _window_for(text, match.end(), var)
        label = _assigned_text(window, var)
        if not label:
            interpolated += 1
            continue
        rows.append((label, _assigned_classes(window, var)))

    for name, params, tag_at, class_at, text_at, _h_span in helpers:
        for call in re.finditer(rf"(?<![\w.]){re.escape(name)}\(", text):
            if any(start <= call.start() < end for start, end in (*factory_spans, *helper_spans)):
                continue  # inside a helper/factory definition
            args, call_end = _call_arguments(text, call.end())
            tag_arg = _literal_string(args[tag_at]) if tag_at < len(args) else None
            if tag_arg not in ("button", "summary"):
                continue
            cls_raw = args[class_at].strip() if class_at is not None and class_at < len(args) else None
            cls_default = params[class_at][1] if class_at is not None else None
            if cls_raw is not None:
                classes = _classes(_class_template(cls_raw, []))
            elif cls_default is not None:
                classes = _classes(cls_default)
            else:
                classes = "(no class)"
            label: str | None = None
            if text_at is not None and text_at < len(args):
                fixed = _fixed_text(args[text_at])
                label = _clean(fixed) if fixed is not None else None
            if not label:
                # Text omitted or empty at call site: check `var.textContent = ...` if assigned to a local.
                assign = re.search(r"(?:(?:const|let)\s+)?(\w+)\s*=\s*$", text[max(0, call.start() - 60): call.start()])
                if assign:
                    window = _window_for(text, call_end, assign.group(1))
                    label = _assigned_text(window, assign.group(1))
                    if classes == "(no class)":
                        classes = _assigned_classes(window, assign.group(1))
            if not label:
                interpolated += 1
                continue
            rows.append((label, classes))

    for name, params, label_at, template, _span in factories:
        for call in re.finditer(rf"(?<![\w.]){re.escape(name)}\(", text):
            if any(start <= call.start() < end for start, end in factory_spans):
                continue  # skip the factory's own declaration header / body
            args = _arguments(text, call.end())
            fixed = _fixed_text(args[label_at]) if label_at < len(args) else None
            label = _clean(fixed) if fixed is not None else None
            if not label:
                interpolated += 1
                continue
            rows.append((label, _resolve_classes(template, params, args)))

    return rows, interpolated


def _sort_key(row: tuple[str, str, str]) -> tuple[str, str, str, str]:
    label, classes, path = row
    return (re.sub(r"^[^\w]+", "", label.replace("[icon] ", "")).casefold(), label, classes, path)


def _cell(value: str) -> str:
    return value.replace("|", "\\|")


def build_ui_control_inventory() -> tuple[str, list[str]]:
    counts: Counter[tuple[str, str, str]] = Counter()
    events: dict[str, Counter[str]] = {}
    interpolated = 0
    for path in _sources():
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        rel = path.relative_to(REPO_ROOT / "web").as_posix()
        rows, skipped = scan_controls(text)
        interpolated += skipped
        for label, classes in rows:
            counts[(label, classes, rel)] += 1
        for name in _EVENT.findall(text):
            events.setdefault(name, Counter())[rel] += 1
    listed = sum(counts.values())
    lines = [
        "# UI control text inventory",
        "",
        "Generated by `python scripts/regenerate_inventories.py` — do not edit. Why it exists and how to read",
        "it: `docs/DESIGN.md` \"References and actions\". Rows are sorted by text so that the controls which say",
        "the same thing sit together: when your diff adds a row, read its neighbours.",
        "",
        f"{listed} controls with fixed text in {len(counts)} rows, {len({key[0] for key in counts})} distinct texts;",
        f"{interpolated} more controls build their text at run time and are not listed.",
        "",
        "## Fixed control text",
        "",
        "| text | classes | file | n |",
        "|---|---|---|---|",
    ]
    for label, classes, rel in sorted(counts, key=_sort_key):
        lines.append(f"| {_cell(label)} | `{_cell(classes)}` | {rel} | {counts[(label, classes, rel)]} |")
    lines += [
        "",
        "## `ouro:*` events and the modules that raise them",
        "",
        "An owner intent that has a door is raised by exactly one module (`ouro:open-project` →",
        "`modules/project_reference.js`).",
        "",
        "| event | raised by |",
        "|---|---|",
    ]
    for name in sorted(events):
        raisers = ", ".join(f"{rel} ×{n}" if n > 1 else rel for rel, n in sorted(events[name].items()))
        lines.append(f"| `{name}` | {raisers} |")
    return "\n".join(lines) + "\n", []
