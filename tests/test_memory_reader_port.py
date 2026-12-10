"""Focused tests for PluginAPI 2.2 ``read_memory`` (``ouroboros.memory/1``) and Memory Atlas CoreReader."""
from __future__ import annotations

import pathlib
from types import SimpleNamespace

import pytest

from ouroboros import extension_loader
from ouroboros.chronicle_store import ChronicleStore
from ouroboros.contracts.plugin_api import (
    MemoryReadError,
    PLUGIN_API_VERSION,
    negotiate_plugin_api,
)
from ouroboros.knowledge import resolve_knowledge_address, write_knowledge_note
from tests._extension_loader_shared import (  # noqa: F401
    _clear_loader_state,
    _prepare_extension,
)

MIND = {"kind": "mind", "task_id": "t1", "focus": {"role": "root", "task_id": "t1"}}
SPAN = {"start": "2026-10-20T10:00:00+00:00", "end": "2026-10-24T18:00:00+00:00", "incomplete": False}


def test_negotiate_accepts_2_1_on_host_2_2():
    assert PLUGIN_API_VERSION == "2.2"
    m21 = SimpleNamespace(type="extension", plugin_api={"version": "2.1", "capabilities": []})
    res = negotiate_plugin_api(m21)
    assert res.ok and res.generation == "2.2"


def test_plugin_api_read_memory_and_refusals(tmp_path: pathlib.Path, monkeypatch):
    drive_root = tmp_path / "drive"
    drive_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OUROBOROS_DATA_DIR", str(drive_root))
    store = ChronicleStore(drive_root)
    store.publish([{"id": "act-1", "kind": "activation", "room_id": "", "author": {"kind": "host"}}])

    page = store.publish_page(
        room_id="1",
        text="Original page text.",
        covers={"mode": "range", "rows": ["r1"], "stream_span": [0, 0], "ts_span": SPAN},
        author=MIND,
    )
    fix = store.correct(page.record["id"], "Signed correction.", MIND)
    assert page.ok and fix.ok

    # Legacy record
    legacy = store.publish([{
        "id": "leg-1",
        "kind": "legacy",
        "room_id": "1",
        "text": "Legacy section text.",
        "covers": {"mode": "legacy", "raw_range": {"pos": [0, 1]}, "ts_span": SPAN},
        "author": MIND,
    }])
    assert legacy.ok

    # Mark (active then released)
    mark_active = store.mark(
        {"kind": "chat_row", "chat_id": "1", "ts": "2026-10-20T00:00:00+00:00", "row_sha256": "a" * 64},
        "Active mark", MIND, room_id="1", scope="room",
    )
    mark_rel = store.mark(
        {"kind": "chat_row", "chat_id": "1", "ts": "2026-10-20T00:01:00+00:00", "row_sha256": "b" * 64},
        "Released mark", MIND, room_id="1", scope="room",
    )
    assert mark_active.ok and mark_rel.ok
    store.release_mark(mark_rel.record["id"], MIND, "done")

    # Account selection & withdrawal divergence check
    acct = store.publish_account(
        room_id="1", text="Account summary",
        sources=[{"id": page.record["id"], "revision": fix.record["id"]}], author=MIND,
    )
    assert acct.ok
    store.select_account(acct.record["id"], shown=True, replaces=[page.record["id"]], reason="tell", author=MIND)

    for topic in ("alpha", "elias", "x", "x-y", "x/z"):
        addr = resolve_knowledge_address(drive_root, topic, scope="global")
        write_knowledge_note(addr, f"# {topic}\n\nBody for {topic}.\n")

    mem_dir = drive_root / "memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    (mem_dir / "identity.md").write_text("# Viper\n", encoding="utf-8")

    code = '''
API = []
def register(api):
    API.append(api)
'''
    loaded = _prepare_extension(
        tmp_path,
        "mem-probe",
        code,
        permissions=["route"],
        extra_frontmatter='plugin_api: "2.1"\n',
    )
    err = extension_loader.load_extension(loaded[0], lambda: {}, drive_root=drive_root)
    assert err is None, err

    import sys
    mod = next(m for _n, m in sys.modules.items() if hasattr(m, "API") and getattr(m, "__file__", "").endswith("plugin.py") and "mem-probe" in getattr(m, "__file__", ""))
    api = mod.API[0]

    # Rooms & records (including legacy record _dated)
    rooms = api.read_memory("catalog", {"area": "rooms"})
    assert rooms["contract"] == "ouroboros.memory/1"
    assert rooms["chronicle"]["state"] == "present"
    assert any(r["room_id"] == "1" for r in rooms["entries"])

    recs = api.read_memory("catalog", {"area": "records", "room_id": "1"})
    assert any(e["id"] == legacy.record["id"] for e in recs["entries"])

    # Document: page, legacy, note, file
    doc = api.read_memory("document", {"address": {"kind": "record", "id": page.record["id"]}})
    assert "Original page text." in doc["text"] and "Signed correction." in doc["text"]
    assert doc["revision"] == fix.record["id"]
    assert doc["told_by"] == acct.record["id"]

    # Withdraw account selection -> told_by must become None
    store.select_account(acct.record["id"], shown=False, replaces=[], reason="withdraw", author=MIND)
    doc_after = api.read_memory("document", {"address": {"kind": "record", "id": page.record["id"]}})
    assert doc_after["told_by"] is None

    leg_doc = api.read_memory("document", {"address": {"kind": "record", "id": legacy.record["id"]}})
    assert "Legacy section text." in leg_doc["text"]

    # Shelf paging across hyphenated/nested topics (Path order != topic string order)
    seen_topics, cursor = [], None
    while True:
        page_s = api.read_memory("catalog", {"area": "shelf", "scope": "global", "limit": 1, **({"cursor": cursor} if cursor else {})})
        seen_topics.extend(e["topic"] for e in page_s["entries"])
        cursor = page_s.get("next")
        if not cursor:
            break
    assert seen_topics == ["alpha", "elias", "x", "x-y", "x/z"]

    # Marks active vs released
    active_marks = api.read_memory("catalog", {"area": "marks", "room_id": "1", "state": "active"})
    assert any(m["id"] == mark_active.record["id"] for m in active_marks["entries"])
    assert not any(m["id"] == mark_rel.record["id"] for m in active_marks["entries"])
    rel_marks = api.read_memory("catalog", {"area": "marks", "room_id": "1", "state": "released"})
    assert any(m["id"] == mark_rel.record["id"] for m in rel_marks["entries"])

    # Story & fingerprint cursor
    story1 = api.read_memory("catalog", {"area": "story", "limit": 1})
    assert story1["state"] == "active" and story1["fingerprint"]
    if story1["next"]:
        story2 = api.read_memory("catalog", {"area": "story", "limit": 1, "cursor": story1["next"]})
        assert story2["fingerprint"] == story1["fingerprint"]

    # Changes baseline + incremental with limit
    baseline = api.read_memory("changes", {})
    assert baseline["since_known"] is False
    new_page = store.publish_page(
        room_id="1", text="New after baseline",
        covers={"mode": "range", "rows": ["r2"], "stream_span": [0, 0], "ts_span": SPAN}, author=MIND,
    )
    inc = api.read_memory("changes", {"position": baseline["position"], "limit": 1})
    assert inc["since_known"] is True and len(inc["entries"]) == 1
    assert inc["entries"][0]["id"] == new_page.record["id"]

    note_doc = api.read_memory("document", {"address": {"kind": "note", "scope": "global", "topic": "elias"}})
    assert "Body for elias." in note_doc["text"]
    ident_doc = api.read_memory("document", {"address": {"kind": "file", "source": "identity"}})
    assert ident_doc["text"] == "# Viper\n"

    with pytest.raises(MemoryReadError) as exc_info:
        api.read_memory("document", {"address": {"kind": "record", "id": "missing-id"}})
    assert exc_info.value.code == "not_found"

    extension_loader.unload_extension("mem-probe")
    with pytest.raises(MemoryReadError) as unload_exc:
        api.read_memory("changes", {})
    assert unload_exc.value.code == "unavailable"
