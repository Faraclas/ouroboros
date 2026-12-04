"""Reduce a partial owner transform to the settings that it actually authors."""

from typing import Any, Mapping


def in_force(document: dict | None, *, present: bool, environ: Mapping[str, str]) -> dict:
    from ouroboros.config import settings_of_document
    from ouroboros.settings_integrity import settings_read_environ

    with settings_read_environ(environ):
        return settings_of_document(document, present=present)


def saved_document(raw: dict, document: dict) -> dict:
    """Keep saved spellings except migrations; don't freeze a synthesized review catalog."""
    from ouroboros.config import coerce_settings_raw
    from ouroboros.review_pool_migration import environment_overridable_keys

    seam = environment_overridable_keys(raw)
    return {key: raw[key] if key in raw and (key in seam or coerce_settings_raw({key: raw[key]})[key] == value)
            else value for key, value in document.items() if key not in seam or key in raw}


def landed_document(proposed: dict, *, view: dict, saved: dict, decided: set[str],
                    environ: Mapping[str, str]) -> dict[str, Any]:
    """Preserve unedited saved keys, but don't persist merely carried environmental settings."""
    from ouroboros.settings_scales import OPTIONAL_BOUND_LEGACY

    landed = {key: value if key in decided else saved[key]
              for key, value in proposed.items() if key in decided or key in saved}
    # Creating the first document can change the default task bounds; saving a foreground
    # safety choice can seed consciousness coverage. Keep the prior value where it moved.
    carried = {*OPTIONAL_BOUND_LEGACY, "OUROBOROS_CONSCIOUSNESS_SAFETY_MODE"}
    after = in_force(landed, present=True, environ=environ)
    for key in carried:
        if key in proposed and key not in landed and after.get(key) != view.get(key):
            landed[key] = proposed[key]
    return landed
