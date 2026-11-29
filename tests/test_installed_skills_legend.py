"""The installed-skills legend makes the registered tool set copyable and stable."""

from types import SimpleNamespace

from ouroboros.context import _build_installed_skills_section
from ouroboros.extension_surface_names import extension_surface_name


def _section(monkeypatch, tmp_path, *rows):
    monkeypatch.setattr("ouroboros.skill_loader.summarize_skills", lambda *_: {"skills": rows})
    return _build_installed_skills_section(SimpleNamespace(drive_root=tmp_path), skills=[])


def _row(name, *, kind="extension", **fields):
    return dict(name=name, type=kind, enabled=True, executable_review=True, **fields)


def test_every_registered_tool_is_listed_in_stable_order(monkeypatch, tmp_path):
    shorts = ["list_connections", "add_connection", "test_connection", "activate_connection", "use_local",
              "clear_active_connection", "capabilities", "screenshot", "click", "key", "type_text", "scroll"]
    names = [extension_surface_name("unix_computer_use", short) for short in shorts]
    surfaces = [{"name": name} for name in names]
    first = _section(monkeypatch, tmp_path, _row("unix_computer_use", tool_surfaces=surfaces))
    reverse = _section(monkeypatch, tmp_path, _row("unix_computer_use", tool_surfaces=list(reversed(surfaces))))
    assert first == reverse
    assert [line for line in first.splitlines() if line.startswith("  Tools:")] == [
        "  Tools: " + ", ".join(sorted(names)),
    ]
    assert first.count('enable_tools("<skill name>") loads') == 1


def test_only_registered_tools_trigger_the_loading_hint(monkeypatch, tmp_path):
    hint = 'enable_tools("<skill name>") loads'
    script = _row("script_tool", kind="script", runnable_via_skill_exec=True)
    no_tools = _row("route_only_extension")
    extension = _row("has_tool", tool_surfaces=[{"name": extension_surface_name("has_tool", "read")}])
    disabled = {**extension, "enabled": False}
    unreviewed = {**extension, "executable_review": False}
    alone = _section(monkeypatch, tmp_path, script, no_tools, disabled, unreviewed)
    assert "  Tools: skill_exec" in alone and "route_only_extension" in alone
    assert hint not in alone and "has_tool" not in alone

    mixed = _section(monkeypatch, tmp_path, script, no_tools, extension)
    assert mixed.count(hint) == 1
    assert all(name in mixed for name in ("script_tool", "route_only_extension", "has_tool"))
