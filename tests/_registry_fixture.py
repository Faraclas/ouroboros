"""Seed a hand-edited legacy registry for tests.

A raw edit of a certified ``projects.json`` is exactly the "valid primary that
disagrees with its certificate" case the registry treats as unproven
chronology. Tests that deliberately model an *older install's* hand-shaped
primary therefore seed it the way such an install looked: ordinary project
metadata and the old empty existence witness. No certified revision is implied.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ouroboros import projects_registry as registry


def write_legacy_registry(root: Path, data: Any) -> Path:
    path = registry._registry_path(root)
    if isinstance(data, dict):
        data = {k: v for k, v in data.items() if k not in {'registry_lineage', 'registry_revision'}}
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    path.with_suffix('.json.committed').write_bytes(b'')
    for suffix in ('.staged', '.restore', '.seal'):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    return path


def establish_empty_registry(root: Path) -> Path:
    """An existing install with no Projects, independent of dialogue coverage."""
    registry._registry_path(root).parent.mkdir(parents=True, exist_ok=True)
    return write_legacy_registry(root, {'schema_version': 2, 'projects': []})
