"""Exact-revision persistence and recovery for ``state/projects.json``.

Carriers under ``<drive_root>/state/``:
  - ``projects.json``: primary registry document. Certified writes seal top-level
    ``registry_lineage`` (UUID) and monotonic ``registry_revision`` (positive int).
  - ``projects.json.committed``: bounded committed carrier — legacy 0-byte witness,
    a v1 ``status="certified"`` envelope holding the single latest exact revision +
    profile identity + primary ``file_identity`` + optional 64-char
    ``legacy_base_digest``, or a v1 ``status="revoked"`` witness. A revoked
    witness keeps the superseded certified payload as ``disputed_payload`` /
    ``disputed_digest`` evidence only; nothing ever restores from it.
  - ``projects.json.seal``: tiny atomic seal binding ``projects.json.committed``'s
    own ``file_identity`` (dev, ino, size, mtime_ns), profile identity, lineage,
    revision, and digest. Because pre-recovery binaries call
    ``projects.json.committed.touch()`` on every write, a downgraded write followed
    by primary loss changes ``.committed``'s stamp and invalidates the seal so the
    superseded revision is never restored.
  - ``projects.json.staged``: transient atomic+fsync pre-commit envelope written
    before replacing ``projects.json`` and removed once ``.committed`` + ``.seal``
    are synced.
  - ``projects.json.restore``: receipt emitted on exact restore so
    :func:`recovery_notice` reports ``{"kind": "exact_registry_restored"}`` until
    the next save.
  - ``projects.json.lock``: existing exclusive writer lock.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import pathlib
import uuid
from typing import Any, Dict, Optional, Tuple

from ouroboros import dialogue_history_evidence as dhe
from ouroboros import install_identity
from ouroboros.contracts.chat_id_policy import project_chat_id
from ouroboros.project_facts import can_be_workspace_shelf, sanitize_project_id
from ouroboros.utils import fsync_folder, machine_json, utc_now_iso, write_bytes_atomic

log = logging.getLogger(__name__)

COMMITTED_FORMAT = "ouroboros.project_registry.committed.v1"
SEAL_FORMAT = "ouroboros.project_registry.seal.v1"
RESTORE_FORMAT = "ouroboros.project_registry.restore.v1"
REGISTRY_LINEAGE_KEY = "registry_lineage"
REGISTRY_REVISION_KEY = "registry_revision"
_PROJECT_MARKER_NAME = ".project.json"


class RegistryUnavailableError(ValueError):
    """Raised when ``projects.json`` cannot serve authoritative state.

    Stores ``.kind`` (never ``.reason``) so supervisor admission handlers inspecting
    ``getattr(exc, "reason", "project_routing_fence_lookup_failed")`` treat a
    registry outage as a lookup failure, not a semantic ``ProjectAdmissionError``.
    """

    def __init__(self, message: str, *, kind: str = "") -> None:
        super().__init__(message)
        self.kind = str(kind)


def primary_path(drive_root: Any) -> pathlib.Path:
    return pathlib.Path(drive_root) / "state" / "projects.json"


def committed_path(drive_root: Any) -> pathlib.Path:
    return pathlib.Path(drive_root) / "state" / "projects.json.committed"


def seal_path(drive_root: Any) -> pathlib.Path:
    return pathlib.Path(drive_root) / "state" / "projects.json.seal"


def staged_path(drive_root: Any) -> pathlib.Path:
    return pathlib.Path(drive_root) / "state" / "projects.json.staged"


def restore_path(drive_root: Any) -> pathlib.Path:
    return pathlib.Path(drive_root) / "state" / "projects.json.restore"


def bindings_path(drive_root: Any) -> pathlib.Path:
    return pathlib.Path(drive_root) / "state" / "project_task_bindings.json"


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _identity_tuple(path: pathlib.Path) -> Optional[Tuple[int, int, int, int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns))


def _file_identity_dict(path: pathlib.Path) -> Optional[Dict[str, int]]:
    ident = _identity_tuple(path)
    if ident is None:
        return None
    dev, ino, size, mtime_ns = ident
    return {"dev": dev, "ino": ino, "size": size, "mtime_ns": mtime_ns}


def _unique_object(pairs: list) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate registry member: {key}")
        result[key] = value
    return result


def _parse_registry_bytes(raw: bytes) -> Dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, ValueError) as exc:
        raise RegistryUnavailableError(
            f"Project registry is corrupt: {exc}", kind="corrupt_primary"
        ) from exc
    if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
        raise RegistryUnavailableError(
            "Project registry must contain a projects array", kind="corrupt_primary"
        )
    return data


def validated_row_chat_ids(data: Dict[str, Any]) -> Optional[frozenset]:
    """Validate row-level identity and return effective reserved chat IDs, or ``None``."""
    rows = data.get("projects")
    if not isinstance(rows, list):
        return None
    seen_ids, seen_chats = set(), set()
    for raw in rows:
        if not isinstance(raw, dict):
            return None
        pid = raw.get("id")
        if not isinstance(pid, str) or not pid or sanitize_project_id(pid) != pid:
            return None
        chat_id = raw.get("chat_id", project_chat_id(pid))
        if type(chat_id) is not int or chat_id <= 0:
            return None
        if pid in seen_ids or chat_id in seen_chats:
            return None
        seen_ids.add(pid)
        seen_chats.add(chat_id)
    return frozenset(seen_chats)


def _root_identity_token(root: pathlib.Path) -> str:
    try:
        resolved = root.resolve(strict=False)
        st = resolved.stat()
        return f"root:{resolved}|{st.st_dev}:{st.st_ino}"
    except OSError:
        return ""


def _profile_identity(root: pathlib.Path) -> Tuple[str, str, str, str]:
    """Return ``("ok"|"unreadable", init_id, install_id, root_token)`` for this profile.

    Checks the same identity kind that was recorded in the certificate so newly
    minted ``state.initialized.json`` or ``state/install.json`` files during a
    profile's normal lifetime never invalidate an earlier cert from this root,
    while any foreign cert (different init/install id or different root dir) or
    unreadable witness is still rejected.
    """
    from supervisor import state_initialization

    status, witness = state_initialization.read_witness(root)
    if status in ("invalid", "unreadable"):
        return "unreadable", "", "", ""
    init_id = str(witness.get("initialization_id") or "") if status == "ok" else ""
    try:
        install_id = str(install_identity.recorded_id(root) or "")
    except Exception:
        return "unreadable", "", "", ""
    return "ok", init_id, install_id, _root_identity_token(root)


def _canonical_profile_token(init_id: str, install_id: str, root_token: str) -> str:
    if init_id:
        return f"init:{init_id}"
    if install_id:
        return f"install:{install_id}"
    return root_token


def _identity_matches(
    cert_id: str,
    profile_status: str,
    init_id: str,
    install_id: str,
    root_token: str,
) -> bool:
    if profile_status != "ok" or not cert_id:
        return False
    if cert_id.startswith("init:"):
        return bool(init_id) and cert_id == f"init:{init_id}"
    if cert_id.startswith("install:"):
        return bool(install_id) and cert_id == f"install:{install_id}"
    if cert_id.startswith("root:"):
        return bool(root_token) and cert_id == root_token
    return False


def _read_envelope(path: pathlib.Path, *, allow_empty_witness: bool) -> Tuple[str, Optional[Dict[str, Any]]]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return "absent", None
    except OSError:
        return "unreadable", None
    if allow_empty_witness and raw == b"":
        return "empty_witness", None
    try:
        env = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, ValueError):
        return "corrupt", None
    if not isinstance(env, dict) or env.get("format") != COMMITTED_FORMAT:
        return "corrupt", None
    status = env.get("status")
    if allow_empty_witness and status == "revoked":
        return ("revoked", env) if isinstance(env.get("reason"), str) and env["reason"] else ("corrupt", None)
    if status != ("certified" if allow_empty_witness else "staged"):
        return "corrupt", None
    lineage, revision, digest, payload = (
        env.get("lineage"), env.get("revision"), env.get("digest"), env.get("payload")
    )
    legacy = env.get("legacy_base_digest", "")
    identity = env.get("identity", "")
    if (
        not isinstance(lineage, str) or not lineage
        or type(revision) is not int or revision <= 0
        or not isinstance(digest, str) or len(digest) != 64
        or not isinstance(payload, str)
        or not isinstance(legacy, str)
        or not isinstance(identity, str)
    ):
        return "corrupt", None
    try:
        payload_bytes = payload.encode("utf-8")
    except UnicodeEncodeError:  # malformed envelope, not an escaped native name within its JSON payload
        return "corrupt", None
    if _sha256_bytes(payload_bytes) != digest:
        return "corrupt", None
    try:
        parsed = _parse_registry_bytes(payload_bytes)
    except RegistryUnavailableError:
        return "corrupt", None
    if (
        parsed.get(REGISTRY_LINEAGE_KEY) != lineage
        or parsed.get(REGISTRY_REVISION_KEY) != revision
        or validated_row_chat_ids(parsed) is None
    ):
        return "corrupt", None
    return status, env


def _seal_matches(root: pathlib.Path, cert: Dict[str, Any], *, allow_touch: bool = False) -> bool:
    try:
        seal = json.loads(seal_path(root).read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
    except (OSError, ValueError):
        return False
    if not isinstance(seal, dict) or seal.get("format") != SEAL_FORMAT:
        return False
    current = _file_identity_dict(committed_path(root))
    recorded = seal.get("committed")
    if not isinstance(recorded, dict) or current is None:
        return False
    if allow_touch:
        # Older boots change mtime, never lineage, revision, digest or file identity.
        # A surviving seal for a *later* revision must not bless two stale copies.
        recorded = {**recorded, "mtime_ns": current["mtime_ns"]}
    return (
        seal.get("identity") == cert.get("identity")
        and seal.get("lineage") == cert.get("lineage")
        and seal.get("revision") == cert.get("revision")
        and seal.get("digest") == cert.get("digest")
        and recorded == current
    )


def _primary_chronology(raw_digest: str, data: Dict[str, Any], cert: Dict[str, Any]) -> str:
    if raw_digest == cert["digest"]:
        return "exact"
    p_lin, p_rev = data.get(REGISTRY_LINEAGE_KEY), data.get(REGISTRY_REVISION_KEY)
    if isinstance(p_lin, str) and p_lin == cert["lineage"] and type(p_rev) is int and 0 < p_rev < cert["revision"]:
        return "proven_stale"
    legacy = cert.get("legacy_base_digest") or ""
    if legacy and raw_digest == legacy:
        return "proven_stale"
    return "unproven"


@dataclasses.dataclass(frozen=True)
class _Observation:
    root: pathlib.Path
    profile_status: str
    profile_identity: str
    primary_state: str
    primary_raw: bytes
    primary_digest: str
    primary_data: Optional[Dict[str, Any]]
    primary_rows_ok: bool
    committed_kind: str
    committed_env: Optional[Dict[str, Any]]
    staged_kind: str
    staged_env: Optional[Dict[str, Any]]
    identity_ok: bool
    seal_ok: bool
    in_flight_staged: bool
    recoverable_first_staged: bool = False


def _is_recoverable_first_create_staged(
    root: pathlib.Path, *, profile_status: str, init_id: str, install_id: str,
    root_token: str, staged_env: Dict[str, Any],
) -> bool:
    if (
        staged_env.get("revision") != 1
        or staged_env.get("legacy_base_digest")
        or staged_env.get("mode") != "save"
        or seal_path(root).exists()
        or restore_path(root).exists()
        or not _identity_matches(staged_env.get("identity", ""), profile_status, init_id, install_id, root_token)
    ):
        return False
    if _bindings_have_evidence(root) or _shelves_have_evidence(root):
        return False
    try:
        return dhe.could_lack_project_history(root)
    except dhe.ProjectHistoryImportPending:
        return False


def _observe(root: pathlib.Path) -> _Observation:
    profile_status, init_id, install_id, root_token = _profile_identity(root)
    profile_id = _canonical_profile_token(init_id, install_id, root_token)
    c_kind, c_env = _read_envelope(committed_path(root), allow_empty_witness=True)
    s_kind, s_env = _read_envelope(staged_path(root), allow_empty_witness=False)

    try:
        p_raw, p_state = primary_path(root).read_bytes(), "present"
    except FileNotFoundError:
        p_raw, p_state = b"", "missing"
    except OSError:
        p_raw, p_state = b"", "unreadable"

    p_digest = _sha256_bytes(p_raw) if p_state == "present" else ""
    p_data: Optional[Dict[str, Any]] = None
    p_rows_ok = False
    if p_state == "present":
        try:
            p_data = _parse_registry_bytes(p_raw)
            p_rows_ok = validated_row_chat_ids(p_data) is not None
        except RegistryUnavailableError:
            pass

    identity_ok = c_kind == "certified" and c_env is not None and _identity_matches(
        c_env.get("identity", ""), profile_status, init_id, install_id, root_token)
    seal_ok = identity_ok and c_env is not None and _seal_matches(root, c_env)

    in_flight = False
    if p_state == "present" and s_kind == "staged" and s_env is not None and s_env["digest"] == p_digest and _identity_matches(
        s_env.get("identity", ""), profile_status, init_id, install_id, root_token):
        if c_kind == "certified" and c_env is not None:
            in_flight = (
                identity_ok
                and s_env["lineage"] == c_env["lineage"]
                and ((s_env["revision"] == c_env["revision"] and s_env["digest"] == c_env["digest"])
                     or (seal_ok and s_env["revision"] == c_env["revision"] + 1))
            )
        else:
            in_flight = (c_kind in ("absent", "empty_witness") and s_env["revision"] == 1
                         and not seal_path(root).exists())

    recoverable_first = (not in_flight and p_state == "missing" and c_kind == "absent"
                         and s_kind == "staged" and s_env is not None
                         and _is_recoverable_first_create_staged(root, profile_status=profile_status,
                             init_id=init_id, install_id=install_id, root_token=root_token, staged_env=s_env))

    return _Observation(
        root=root, profile_status=profile_status, profile_identity=profile_id, primary_state=p_state,
        primary_raw=p_raw, primary_digest=p_digest, primary_data=p_data, primary_rows_ok=p_rows_ok,
        committed_kind=c_kind, committed_env=c_env, staged_kind=s_kind, staged_env=s_env,
        identity_ok=identity_ok, seal_ok=seal_ok, in_flight_staged=in_flight,
        recoverable_first_staged=recoverable_first)


def _classify(obs: _Observation) -> str:
    """Single shared decision table for ``read_primary``, ``save``, and ``reconcile``."""
    if obs.staged_kind != "absent":
        if obs.in_flight_staged:
            return "in_flight_staged"
        if (
            obs.primary_state == "present"
            and obs.committed_kind == "certified"
            and obs.committed_env is not None
            and obs.identity_ok
            and obs.seal_ok
            and obs.primary_digest == obs.committed_env["digest"]
            and _file_identity_dict(primary_path(obs.root)) == obs.committed_env.get("primary")
        ):
            return "rolled_back_staged_certified"
        if (
            obs.primary_state == "present"
            and obs.committed_kind in ("absent", "empty_witness")
            and obs.staged_kind == "staged"
            and obs.staged_env is not None
            and obs.staged_env.get("revision") == 1
            and not seal_path(obs.root).exists()
            and obs.primary_data is not None
            and REGISTRY_REVISION_KEY not in obs.primary_data
            and REGISTRY_LINEAGE_KEY not in obs.primary_data
            and obs.staged_env.get("legacy_base_digest") == obs.primary_digest
        ):
            return "rolled_back_staged_legacy"
        if obs.recoverable_first_staged:
            return "staged_first_create"
        return "ambiguous_staged"

    if obs.committed_kind == "revoked":
        return "certificate_revoked"
    if obs.committed_kind in ("corrupt", "unreadable"):
        return "certificate_corrupt"
    if obs.primary_state == "unreadable":
        return "unreadable_primary"

    if obs.committed_kind == "certified" and obs.committed_env is not None:
        if not obs.identity_ok:
            return "certificate_identity_mismatch"
        if not obs.seal_ok:
            return "certificate_witness_changed"
        if obs.primary_state == "missing":
            return "missing_certified"
        if obs.primary_data is None:
            return "corrupt_certified"
        chronology = _primary_chronology(obs.primary_digest, obs.primary_data, obs.committed_env)
        if chronology == "exact":
            return "exact"
        if chronology == "proven_stale":
            return "stale_certified"
        return "corrupt_certified" if not obs.primary_rows_ok else "unproven_certified"

    if obs.primary_state == "missing":
        return "missing_uncertified"
    # Only a genuine legacy document predates certification. A stamped primary
    # whose committed witness vanished might itself be an older revision.
    if (seal_path(obs.root).exists() or (obs.primary_data is not None and
            (REGISTRY_LINEAGE_KEY in obs.primary_data or REGISTRY_REVISION_KEY in obs.primary_data))):
        return "certificate_corrupt"
    return "uncertified_present" if obs.primary_data is not None else "uncertified_corrupt"


def _atomic_write_synced(target: pathlib.Path, raw: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    write_bytes_atomic(target, raw, fsync=True)
    fsync_folder(target.parent)


def _unlink_synced(target: pathlib.Path) -> None:
    try:
        target.unlink(missing_ok=True)
        fsync_folder(target.parent)
    except OSError:
        log.debug("unlink failed for %s", target, exc_info=True)


def _bindings_have_evidence(root: pathlib.Path) -> bool:
    try:
        raw = bindings_path(root).read_bytes()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if not raw.strip():
        return False
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return True
    if not isinstance(parsed, dict):
        return True
    bindings = parsed.get("bindings")
    return len(bindings) > 0 if isinstance(bindings, dict) else bool(parsed)


def _shelves_have_evidence(root: pathlib.Path) -> bool:
    try:
        entries = list((root / "projects").iterdir())
    except FileNotFoundError:
        return False
    except OSError:
        return True
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        pid = sanitize_project_id(entry.name)
        if not pid:
            continue
        if not can_be_workspace_shelf(pid) or (entry / _PROJECT_MARKER_NAME).exists():
            return True
    return False


def has_registry_evidence(drive_root: Any) -> bool:
    """Whether any local filesystem carrier proves a Project registry previously existed."""
    root = pathlib.Path(drive_root)
    return (
        committed_path(root).exists()
        or seal_path(root).exists()
        or staged_path(root).exists()
        or restore_path(root).exists()
        or _bindings_have_evidence(root)
        or _shelves_have_evidence(root)
    )


def could_be_first_registry(drive_root: Any, *, raise_on_pending: bool = False) -> bool:
    """True ONLY when ``projects.json`` is absent AND neither local registry evidence
    nor saved Project dialogue history exists."""
    root = pathlib.Path(drive_root)
    if primary_path(root).exists() or has_registry_evidence(root):
        return False
    try:
        return dhe.could_lack_project_history(root)
    except dhe.ProjectHistoryImportPending:
        if raise_on_pending:
            raise
        return False


def _build_envelope(
    *,
    identity: str,
    status: str,
    lineage: str,
    revision: int,
    payload_text: str,
    digest: str,
    legacy_base_digest: str,
    mode: str,
    primary_id: Optional[Dict[str, int]] = None,
) -> bytes:
    env: Dict[str, Any] = {
        "format": COMMITTED_FORMAT,
        "status": status,
        "identity": identity,
        "lineage": lineage,
        "revision": revision,
        "digest": digest,
        "mode": mode,
        "legacy_base_digest": legacy_base_digest,
        "payload": payload_text,
    }
    if primary_id is not None:
        env["primary"] = primary_id
    return machine_json(env).encode("utf-8")


def _commit_certified(
    root: pathlib.Path,
    *,
    identity: str,
    lineage: str,
    revision: int,
    payload_text: str,
    digest: str,
    legacy_base_digest: str,
    mode: str,
    clear_restore: bool = True,
) -> Optional[Dict[str, int]]:
    """Write ``.committed``, bind its file stamp into ``.seal``, and clear ``.staged``."""
    p_id = _file_identity_dict(primary_path(root))
    c_path = committed_path(root)
    _atomic_write_synced(
        c_path,
        _build_envelope(
            identity=identity, status="certified", lineage=lineage, revision=revision,
            payload_text=payload_text, digest=digest, legacy_base_digest=legacy_base_digest,
            mode=mode, primary_id=p_id,
        ),
    )
    seal = {
        "format": SEAL_FORMAT,
        "identity": identity,
        "lineage": lineage,
        "revision": revision,
        "digest": digest,
        "committed": _file_identity_dict(c_path),
    }
    _atomic_write_synced(seal_path(root), machine_json(seal).encode("utf-8"))
    _unlink_synced(staged_path(root))
    if clear_restore:
        _unlink_synced(restore_path(root))
    return p_id


def _publish(root: pathlib.Path, *, payload_text: str, identity: str, lineage: str,
             revision: int, legacy_base_digest: str, mode: str, replace_primary: bool = True,
             clear_restore: bool = True) -> Optional[Dict[str, int]]:
    """Keep the exact payload recoverable between publishing the primary and sealing it."""
    raw = payload_text.encode("utf-8")
    fields = dict(identity=identity, lineage=lineage, revision=revision, payload_text=payload_text,
                  digest=_sha256_bytes(raw), legacy_base_digest=legacy_base_digest, mode=mode)
    _atomic_write_synced(staged_path(root), _build_envelope(status="staged", **fields))
    if replace_primary:
        _atomic_write_synced(primary_path(root), raw)
    return _commit_certified(root, **fields, clear_restore=clear_restore)


def _revoke_certified(root: pathlib.Path, *, reason: str, cert: Optional[Dict[str, Any]]) -> None:
    env = {
        "format": COMMITTED_FORMAT,
        "status": "revoked",
        "reason": str(reason),
        "revoked_at": utc_now_iso(),
        "revoked_lineage": str((cert or {}).get("lineage") or ""),
        "revoked_revision": int((cert or {}).get("revision") or 0),
    }
    if cert and isinstance(cert.get("payload"), str):
        # The bytes in dispute stay readable as evidence; a revoked status never restores.
        env["disputed_payload"] = cert["payload"]
        env["disputed_digest"] = str(cert.get("digest") or "")
    _atomic_write_synced(committed_path(root), machine_json(env).encode("utf-8"))
    _unlink_synced(seal_path(root))
    _unlink_synced(restore_path(root))


_READ_ERRORS: Dict[str, Tuple[str, str]] = {
    "ambiguous_staged": ("ambiguous_staged_commit", "Project registry has an unresolved staged commit"),
    "staged_first_create": ("ambiguous_staged_commit", "Project registry has an unresolved first-creation staged commit"),
    "certificate_revoked": ("certificate_revoked", "Project registry certificate was revoked"),
    "certificate_corrupt": ("certificate_corrupt", "Project registry committed carrier is corrupt"),
    "certificate_identity_mismatch": ("certificate_identity_mismatch", "Project registry certificate does not belong to this profile"),
    "certificate_witness_changed": ("certificate_witness_changed", "Project registry committed witness changed outside certified writers"),
    "unreadable_primary": ("unreadable_primary", "Project registry is unreadable"),
    "missing_certified": ("missing_with_evidence", "Project registry is missing while a committed revision exists"),
    "corrupt_certified": ("corrupt_primary", "Project registry is corrupt; reconcile required"),
    "stale_certified": ("stale_primary", "Project registry primary is a stale earlier revision; reconcile required"),
    "unproven_certified": ("unproven_primary_chronology", "Project registry diverges from certified revision with unproven chronology"),
    "uncertified_corrupt": ("corrupt_primary", "Project registry is corrupt"),
}


_SERVABLE = frozenset({"exact", "in_flight_staged", "rolled_back_staged_certified",
                       "rolled_back_staged_legacy", "uncertified_present"})


def _carrier_stamp(root: pathlib.Path) -> tuple:
    return tuple(_identity_tuple(p) for p in (
        committed_path(root), staged_path(root), primary_path(root), seal_path(root)))


def read_primary(drive_root: Any, *, allow_missing: bool = False) -> Tuple[Dict[str, Any], bool]:
    """Read one verified registry revision. Returns ``(data, present)``."""
    root = pathlib.Path(drive_root)
    before = _carrier_stamp(root)
    obs = _observe(root)
    verdict = _classify(obs)
    if verdict not in _SERVABLE and _carrier_stamp(root) != before:
        # An unlocked read crossed a certified write and may have mixed two revisions'
        # carriers. Observe once more; a contradiction that persists is a real refusal.
        obs = _observe(root)
        verdict = _classify(obs)

    if verdict in _SERVABLE:
        assert obs.primary_data is not None
        return obs.primary_data, True

    if verdict == "missing_uncertified":
        try:
            fresh = could_be_first_registry(root, raise_on_pending=True)
        except dhe.ProjectHistoryImportPending as exc:
            raise RegistryUnavailableError(
                f"Project history import is pending: {exc}", kind="history_import_pending"
            ) from exc
        if fresh:
            if allow_missing:
                return {"projects": []}, False
            raise FileNotFoundError(str(primary_path(root)))
        raise RegistryUnavailableError(
            "Project registry is missing while profile evidence or history exists",
            kind="missing_with_evidence",
        )

    kind, message = _READ_ERRORS[verdict]
    raise RegistryUnavailableError(message, kind=kind)


def save(drive_root: Any, data: Dict[str, Any], *, return_lens: bool = False) -> Optional[Tuple[tuple, frozenset]]:
    """Atomically stage, publish, certify, and seal a new registry revision.

    Caller must hold ``projects_registry._file_write_lock(primary_path(drive_root))``.
    When ``return_lens=True``, returns ``(authority_carrier_stamp, chat_ids)`` if
    committed/seal carriers are present, staged is absent, and profile carrier stamps
    remained unchanged across publish; otherwise returns ``None``.
    """
    root = pathlib.Path(drive_root)
    if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
        raise ValueError("Project registry payload must contain a projects list")
    chats = validated_row_chat_ids(data)
    if chats is None:
        raise ValueError("Project registry payload has invalid or duplicate row identities")

    pre_profile = _profile_carrier_stamps(root) if return_lens else None
    obs = _observe(root)
    if obs.profile_status != "ok":
        raise RegistryUnavailableError(
            "Cannot save while profile initialization witness is invalid or unreadable",
            kind="certificate_identity_mismatch",
        )
    verdict = _classify(obs)

    if verdict == "in_flight_staged" and obs.staged_env is not None:
        _settle_staged_observation(root, obs, verdict)
        pre_profile = _profile_carrier_stamps(root) if return_lens else None
        obs = _observe(root)
        verdict = _classify(obs)
    elif verdict in ("rolled_back_staged_certified", "rolled_back_staged_legacy"):
        _unlink_synced(staged_path(root))
        pre_profile = _profile_carrier_stamps(root) if return_lens else None
        obs = _observe(root)
        verdict = _classify(obs)

    if verdict == "exact" and obs.committed_env is not None:
        lineage = obs.committed_env["lineage"]
        next_revision = obs.committed_env["revision"] + 1
        legacy_base_digest = obs.committed_env.get("legacy_base_digest", "")
    elif verdict == "uncertified_present" and obs.primary_data is not None:
        lineage, next_revision, legacy_base_digest = uuid.uuid4().hex, 1, obs.primary_digest
    elif verdict == "missing_uncertified":
        try:
            fresh = could_be_first_registry(root, raise_on_pending=True)
        except dhe.ProjectHistoryImportPending as exc:
            raise RegistryUnavailableError(
                f"Cannot initialize registry while history import is pending: {exc}",
                kind="history_import_pending",
            ) from exc
        if not fresh:
            raise RegistryUnavailableError(
                "Cannot overwrite missing primary while profile evidence exists",
                kind="missing_with_evidence",
            )
        lineage, next_revision, legacy_base_digest = uuid.uuid4().hex, 1, ""
    else:
        kind, message = _READ_ERRORS[verdict]
        raise RegistryUnavailableError(f"Cannot save: {message}", kind=kind)

    payload_text = machine_json({**data, REGISTRY_LINEAGE_KEY: lineage, REGISTRY_REVISION_KEY: next_revision})
    root.mkdir(parents=True, exist_ok=True)
    _publish(root, identity=obs.profile_identity or _root_identity_token(root), lineage=lineage,
             revision=next_revision, payload_text=payload_text, legacy_base_digest=legacy_base_digest, mode="save")
    stamp = authority_carrier_stamp(root) if return_lens else None
    if stamp is None or stamp[1] is None or stamp[2] is None or stamp[3] is not None or pre_profile != stamp[-2:]:
        return None
    return (stamp, chats)


def ensure_empty_registry_for_shelf(drive_root: Any, project_id: str) -> bool:
    """Certify an empty registry once before creating a non-``proj_*`` shelf on a
    genuinely fresh profile so later reads and first Project creation do not mistake
    an admitted non-room shelf for lost registry authority.
    """
    pid = sanitize_project_id(project_id)
    if not pid or can_be_workspace_shelf(pid):
        return False
    root = pathlib.Path(drive_root)
    if primary_path(root).exists() or (root / "projects" / pid).exists():
        return False
    from ouroboros.contracts.schema_versions import with_schema_version
    from ouroboros.projects_registry import _REGISTRY_SCHEMA_VERSION, _file_write_lock

    with _file_write_lock(primary_path(root)):
        obs = _observe(root)
        if _classify(obs) != "missing_uncertified":
            return False
        if obs.profile_status != "ok":
            raise RegistryUnavailableError(
                "Cannot initialize registry before creating shelf while profile witness is unreadable",
                kind="certificate_identity_mismatch",
            )
        try:
            fresh = could_be_first_registry(root, raise_on_pending=True)
        except dhe.ProjectHistoryImportPending as exc:
            raise RegistryUnavailableError(
                f"Cannot initialize registry before creating shelf while history import is pending: {exc}",
                kind="history_import_pending",
            ) from exc
        if not fresh:
            return False
        save(root, with_schema_version({"projects": []}, _REGISTRY_SCHEMA_VERSION))
        return True


def _outcome(
    status: str, reason: str, *, restored: bool = False, upgraded: bool = False, revision: int = 0
) -> Dict[str, Any]:
    return {"status": status, "restored": restored, "upgraded": upgraded, "reason": reason, "revision": revision}


def _restore_exact(
    root: pathlib.Path, cert: Dict[str, Any], restored_from: str, *, identity: str = ""
) -> Dict[str, Any]:
    payload_text = cert["payload"]
    _atomic_write_synced(primary_path(root), payload_text.encode("utf-8"))
    primary_id = _publish(
        root, identity=(identity or cert["identity"]), lineage=cert["lineage"], revision=cert["revision"],
        payload_text=payload_text, replace_primary=False,
        legacy_base_digest=cert.get("legacy_base_digest", ""), mode="restore", clear_restore=False,
    )
    receipt = {"format": RESTORE_FORMAT, "kind": "exact_registry_restored", "lineage": cert["lineage"],
               "revision": cert["revision"], "digest": cert["digest"], "primary": primary_id,
               "restored_from": restored_from, "restored_at": utc_now_iso()}
    _atomic_write_synced(restore_path(root), machine_json(receipt).encode("utf-8"))
    log.warning("Project registry exact revision restored (reason=%s, lineage=%s, rev=%s)",
                restored_from, cert["lineage"], cert["revision"])
    return _outcome("restored", f"{restored_from}_primary", restored=True, revision=cert["revision"])


def _settle_staged_observation(root: pathlib.Path, obs: _Observation, verdict: str) -> Dict[str, Any]:
    assert obs.staged_env is not None
    if verdict == "staged_first_create":
        _atomic_write_synced(primary_path(root), obs.staged_env["payload"].encode("utf-8"))
    _commit_certified(
        root, identity=obs.profile_identity, lineage=obs.staged_env["lineage"],
        revision=obs.staged_env["revision"], payload_text=obs.staged_env["payload"],
        digest=obs.staged_env["digest"], legacy_base_digest=obs.staged_env.get("legacy_base_digest", ""),
        mode="reconcile_staged",
    )
    return _outcome("settled_staged", "reconcile_staged", revision=obs.staged_env["revision"])


def settle_recoverable_staged(drive_root: Any, *, _locked: bool = False) -> bool:
    """Settle a clean same-profile first-creation ``.staged`` intent before mutation reads."""
    root = pathlib.Path(drive_root)
    if primary_path(root).exists() or not staged_path(root).exists():
        return False
    if not _locked:
        from ouroboros.projects_registry import _file_write_lock

        with _file_write_lock(primary_path(root)):
            return settle_recoverable_staged(root, _locked=True)
    obs = _observe(root)
    if _classify(obs) != "staged_first_create" or obs.staged_env is None:
        return False
    _settle_staged_observation(root, obs, "staged_first_create")
    return True


def reconcile(drive_root: Any, *, _locked: bool = False) -> Dict[str, Any]:
    """Reconcile ``projects.json`` against its exact certified revision.

    Never reconstructs rooms from shelves, markers, or bindings; never restores a
    foreign or superseded/unsealed certificate; never overwrites a primary with
    unproven chronology.
    """
    if not _locked:
        from ouroboros.projects_registry import _file_write_lock

        with _file_write_lock(primary_path(drive_root)):
            return reconcile(drive_root, _locked=True)

    root = pathlib.Path(drive_root)
    obs = _observe(root)
    verdict = _classify(obs)

    if verdict in ("in_flight_staged", "staged_first_create") and obs.staged_env is not None:
        return _settle_staged_observation(root, obs, verdict)

    if verdict == "rolled_back_staged_certified" and obs.committed_env is not None:
        _unlink_synced(staged_path(root))
        return _outcome("ok", "rolled_back_staged", revision=obs.committed_env["revision"])

    if verdict == "rolled_back_staged_legacy":
        _unlink_synced(staged_path(root))
        obs = _observe(root)
        verdict = _classify(obs)

    if verdict == "exact" and obs.committed_env is not None:
        if (
            _file_identity_dict(primary_path(root)) != obs.committed_env.get("primary")
            or obs.committed_env.get("identity") != obs.profile_identity
        ):
            _publish(
                root, identity=obs.profile_identity, lineage=obs.committed_env["lineage"],
                revision=obs.committed_env["revision"], payload_text=obs.committed_env["payload"],
                replace_primary=False,
                legacy_base_digest=obs.committed_env.get("legacy_base_digest", ""),
                mode=str(obs.committed_env.get("mode") or "save"), clear_restore=False,
            )
        return _outcome("ok", "exact", revision=obs.committed_env["revision"])

    if verdict in ("missing_certified", "corrupt_certified", "stale_certified") and obs.committed_env is not None:
        return _restore_exact(
            root, obs.committed_env, verdict.removesuffix("_certified"), identity=obs.profile_identity
        )

    if (
        verdict == "certificate_witness_changed"
        and obs.committed_env is not None
        and obs.primary_state == "present"
        and obs.primary_digest == obs.committed_env["digest"]
        and _seal_matches(root, obs.committed_env, allow_touch=True)
    ):
        # A pre-recovery binary's boot touches ``.committed`` without writing. The
        # certified payload still verifies and the primary is byte-exact to it, so
        # no other revision is in question: reseal instead of revoking.
        _publish(
            root, identity=obs.profile_identity, lineage=obs.committed_env["lineage"],
            revision=obs.committed_env["revision"], payload_text=obs.committed_env["payload"],
            replace_primary=False,
            legacy_base_digest=obs.committed_env.get("legacy_base_digest", ""),
            mode=str(obs.committed_env.get("mode") or "save"), clear_restore=False,
        )
        log.warning("Project registry witness touched outside certified writers; exact primary resealed")
        return _outcome("ok", "witness_resealed", revision=obs.committed_env["revision"])

    if verdict in ("unproven_certified", "certificate_witness_changed"):
        _revoke_certified(root, reason=verdict, cert=obs.committed_env)
        log.warning("Project registry certificate revoked (%s)", verdict)
        return _outcome("incomplete", _READ_ERRORS[verdict][0])

    if verdict == "missing_uncertified":
        try:
            fresh = could_be_first_registry(root, raise_on_pending=True)
        except dhe.ProjectHistoryImportPending:
            return _outcome("incomplete", "history_import_pending")
        return _outcome("fresh", "fresh") if fresh else _outcome("incomplete", "missing_with_evidence")

    if verdict == "uncertified_present" and obs.primary_data is not None:
        if obs.profile_status != "ok":
            return _outcome("incomplete", "certificate_identity_mismatch")
        if not obs.primary_rows_ok:
            return _outcome("incomplete", "corrupt_primary")
        lineage = uuid.uuid4().hex
        upgraded = {**obs.primary_data, REGISTRY_LINEAGE_KEY: lineage, REGISTRY_REVISION_KEY: 1}
        _publish(root, identity=obs.profile_identity, lineage=lineage, revision=1,
                 payload_text=machine_json(upgraded),
                 legacy_base_digest=obs.primary_digest, mode="upgrade")
        return _outcome("upgraded", "legacy_upgraded", upgraded=True, revision=1)

    return _outcome("incomplete", _READ_ERRORS[verdict][0])


def recovery_notice(drive_root: Any) -> Optional[Dict[str, str]]:
    """Return ``{"kind": "exact_registry_restored"}`` while the current primary
    matches the last exact restore receipt."""
    root = pathlib.Path(drive_root)
    try:
        receipt = json.loads(restore_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(receipt, dict)
        or receipt.get("format") != RESTORE_FORMAT
        or receipt.get("kind") != "exact_registry_restored"
        or not isinstance(receipt.get("digest"), str)
        or len(receipt["digest"]) != 64
    ):
        return None
    try:
        raw = primary_path(root).read_bytes()
    except OSError:
        return None
    return {"kind": "exact_registry_restored"} if _sha256_bytes(raw) == receipt["digest"] else None


def _profile_carrier_stamps(root: pathlib.Path) -> tuple:
    from supervisor import state_initialization

    return (
        _identity_tuple(state_initialization.witness_path(root)),
        _identity_tuple(root / install_identity.IDENTITY_PATH),
    )


def authority_carrier_stamp(drive_root: Any) -> Optional[tuple]:
    """Only memoize an existing primary. First-use has more inputs (including WAL
    and importable files); an empty result there is not a reusable partition."""
    root = pathlib.Path(drive_root)
    p_id = _identity_tuple(primary_path(root))
    if p_id is None:
        return None
    return (p_id, *(_identity_tuple(p) for p in (
        committed_path(root), seal_path(root), staged_path(root),
    )), *_profile_carrier_stamps(root))
