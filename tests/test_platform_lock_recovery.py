"""Owner death, age and kernel ownership are separate lock observations."""

import errno
import os
import subprocess
import sys
import time

import pytest

from ouroboros import platform_layer as platform
from ouroboros.platform_layer import acquire_exclusive_file_lock, release_exclusive_file_lock


def _tier(monkeypatch, enforced):
    monkeypatch.setattr(platform, "kernel_file_locks_enforced", lambda path: enforced, raising=False)


def _refusing(code):
    def refuse(fd):
        raise OSError(code, "injected kernel refusal")
    return refuse


@pytest.mark.parametrize("age", [0, 120], ids=["fresh", "old"])
def test_dead_owner_recovery_keeps_kernel_exclusion(tmp_path, monkeypatch, age):
    lock = tmp_path / "state.lock"
    fd = platform.acquire_exclusive_file_lock(lock, metadata="pid=424242\n")
    assert fd is not None
    try:
        os.utime(lock, (time.time() - age,) * 2)
        monkeypatch.setattr(platform, "pid_is_alive", lambda pid: False)
        assert platform.acquire_exclusive_file_lock(
            lock, timeout_sec=0.1, stale_sec=90, owner_aware_stale=True,
        ) is None
        assert lock.read_text() == "pid=424242\n"
    finally:
        platform.release_exclusive_file_lock(lock, fd)


@pytest.mark.parametrize("metadata,owner_aware", [("unknown\n", True), ("pid=424242\n", False)])
def test_unproven_or_unrequested_owner_recovery_keeps_age_grace(tmp_path, monkeypatch, metadata, owner_aware):
    lock = tmp_path / "state.lock"
    lock.write_text(metadata)
    monkeypatch.setattr(platform, "pid_is_alive", lambda pid: False)
    assert platform.acquire_exclusive_file_lock(
        lock, timeout_sec=0.1, stale_sec=90, owner_aware_stale=owner_aware,
    ) is None
    assert lock.read_text() == metadata
    os.utime(lock, (0, 0))
    fd = platform.acquire_exclusive_file_lock(
        lock, timeout_sec=1, stale_sec=90, owner_aware_stale=owner_aware,
    )
    assert fd is not None
    platform.release_exclusive_file_lock(lock, fd)


@pytest.mark.serial
def test_fresh_lock_of_reaped_process_is_recovered_within_caller_budget(tmp_path):
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=10)
    assert not platform.pid_is_alive(child.pid)
    lock = tmp_path / "usage_attempts.lock"
    lock.write_text(f"pid={child.pid}\n")
    started = time.monotonic()
    fd = platform.acquire_exclusive_file_lock(
        lock, timeout_sec=2, stale_sec=90, owner_aware_stale=True,
    )
    assert fd is not None
    try:
        assert time.monotonic() - started < 2
        assert f"pid={os.getpid()}" in lock.read_text()
    finally:
        platform.release_exclusive_file_lock(lock, fd)


@pytest.mark.parametrize("creation", [FileExistsError, PermissionError])
@pytest.mark.parametrize("windows", [True, False], ids=["windows", "posix"])
def test_a_name_that_refuses_its_probe_mid_release_is_contention_only_on_windows(
        tmp_path, monkeypatch, creation, windows):
    """Windows refuses to open a name while its holder deletes it (delete pending, or the
    deleter's handle shares no access), so a pre-send accounting wait must re-contend.
    The same refusal on POSIX stays a permission failure that fails closed."""
    lock = tmp_path / "usage_attempts.lock"
    opened = os.open

    def releasing_holder(path, flags, *args, **kwargs):
        if str(path) != str(lock):
            return opened(path, flags, *args, **kwargs)
        if flags & os.O_CREAT:
            raise creation(17 if creation is FileExistsError else 13, "held")
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(platform, "kernel_file_locks_enforced", lambda path: True)
    monkeypatch.setattr(platform, "IS_WINDOWS", windows)
    monkeypatch.setattr(os, "open", releasing_holder)
    outcome = {}
    assert platform.acquire_exclusive_file_lock(lock, timeout_sec=0.1, outcome=outcome) is None
    assert outcome == {"reason": "contention" if windows else "permission", "errno": 13}


@pytest.mark.skipif(platform.IS_WINDOWS, reason="recovery unlinks under the POSIX flock")
def test_owner_aware_lock_recovers_after_its_descriptor_is_released(tmp_path, monkeypatch):
    path = tmp_path / "state.lock"
    monkeypatch.setattr(platform, "pid_is_alive", lambda pid: True)
    options = dict(timeout_sec=0, stale_sec=600, owner_aware_stale=True)
    metadata = f"pid={os.getpid()} op=test\n"
    flock = platform.file_lock_exclusive_nb
    before_hold = []

    def observe_hold(fd):
        if platform._lock_identity(fd)[:2] == platform._lock_identity(path)[:2]:
            before_hold.append(path.read_text(encoding="utf-8"))
        flock(fd)

    with monkeypatch.context() as observed:
        observed.setattr(platform, "file_lock_exclusive_nb", observe_hold)
        fd = acquire_exclusive_file_lock(path, metadata=metadata, **options)
    assert fd is not None
    try:
        assert before_hold == [f"pid={os.getpid()} ouroboros_flock=... op=test\n"]
        stamp = path.read_text(encoding="utf-8")  # the marker rides INSIDE the first line:
        assert stamp == f"pid={os.getpid()} ouroboros_flock=won op=test\n"  # pid first, op last
        identity = platform._lock_identity(path)
        assert identity[:2] == platform._lock_identity(fd)[:2]
        for enforced in (True, False):
            with monkeypatch.context() as tier:
                _tier(tier, enforced)
                for owner_aware in (True, False):
                    assert acquire_exclusive_file_lock(
                        path, timeout_sec=0, stale_sec=600, owner_aware_stale=owner_aware,
                    ) is None
                    assert platform._lock_identity(path) == identity
                    assert path.read_text(encoding="utf-8") == stamp
    finally:
        os.close(fd)  # End the hold, but leave the sidecar as on ordinary process exit.
    assert platform._lock_identity(path) == identity
    assert acquire_exclusive_file_lock(path, timeout_sec=0, stale_sec=600) is None
    with monkeypatch.context() as name_tier:
        _tier(name_tier, False)
        assert acquire_exclusive_file_lock(path, **options) is None
    assert platform._lock_identity(path) == identity and path.read_text(encoding="utf-8") == stamp
    with monkeypatch.context() as refused:
        refused.setattr(platform, "file_lock_exclusive_nb", _refusing(errno.EIO))
        outcome = {}
        assert acquire_exclusive_file_lock(path, outcome=outcome, **options) is None
        assert outcome == {"reason": "kernel_refused", "errno": errno.EIO}
        assert platform._lock_identity(path) == identity
    recovered = acquire_exclusive_file_lock(path, **options)
    assert recovered is not None
    release_exclusive_file_lock(path, recovered)


@pytest.mark.skipif(platform.IS_WINDOWS, reason="recovery unlinks under the POSIX flock")
def test_store_name_lock_recovers_a_released_sidecar_on_a_writable_only_volume(tmp_path, monkeypatch):
    import fcntl

    from ouroboros.store import StoreBusy, name_lock

    path = tmp_path / "state" / "packs_sweep.lock"
    flock = platform.file_lock_exclusive_nb

    def writable_flock(fd):
        if fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
            raise OSError(errno.EBADF, "Volume requires a writable descriptor for exclusive locking")
        flock(fd)

    monkeypatch.setattr(platform, "file_lock_exclusive_nb", writable_flock)

    def attempt():
        try:
            with name_lock(tmp_path, path.name, timeout_sec=0):
                assert path.exists()
                return "acquired"
        except StoreBusy as error:
            return error.reason

    fd = acquire_exclusive_file_lock(path, owner_aware_stale=True, timeout_sec=0)
    assert fd is not None
    try:
        stamp = path.read_bytes()
        assert stamp.startswith(f"pid={os.getpid()} ouroboros_flock=won ".encode())
        identity = platform._lock_identity(path)
        held = attempt()
        assert platform._lock_identity(path) == identity
    finally:
        os.close(fd)

    with monkeypatch.context() as refused:
        refused.setattr(platform, "file_lock_exclusive_nb", _refusing(errno.EIO))
        technical_refusal = attempt()
        assert platform._lock_identity(path) == identity and path.read_bytes() == stamp

    real_open = os.open

    def readonly_open(name, flags, *args, **kwargs):
        if name == str(path) and flags & os.O_ACCMODE == os.O_RDWR:
            raise PermissionError(errno.EACCES, "No writable access to this sidecar")
        return real_open(name, flags, *args, **kwargs)

    with monkeypatch.context() as readonly:
        readonly.setattr(os, "open", readonly_open)
        assert attempt() == "kernel_refused"
        assert platform._lock_identity(path) == identity and path.read_bytes() == stamp

    released = attempt()  # Same living PID, but the first descriptor has really closed.
    assert (held, technical_refusal, released) == ("contention", "kernel_refused", "acquired")
    assert not path.exists()


def test_owner_aware_lock_keeps_unproven_live_pid_on_both_tiers(tmp_path, monkeypatch):
    path = tmp_path / "state.lock"
    metadata = f"pid={os.getpid()} op=test\n"  # Also the last state a pre-lock creator can publish.
    monkeypatch.setattr(platform, "pid_is_alive", lambda pid: True)
    options = dict(timeout_sec=0, stale_sec=1, owner_aware_stale=True)
    for enforced in (True, False):
        _tier(monkeypatch, enforced)
        path.write_text(metadata, encoding="utf-8")
        os.utime(path, (0.0, 0.0))
        assert acquire_exclusive_file_lock(path, **options) is None
        assert path.read_text(encoding="utf-8") == metadata


@pytest.mark.parametrize(("owner_aware", "enforced"), [
    pytest.param(False, True, id="ordinary-lock"),
    pytest.param(True, False, id="owner-aware-name-tier"),
    pytest.param(True, True, id="windows-owner-aware", marks=pytest.mark.skipif(
        not platform.IS_WINDOWS, reason="native Windows lock")),
])
def test_other_lock_modes_keep_their_stamp_format(tmp_path, monkeypatch, owner_aware, enforced):
    path = tmp_path / "state.lock"
    _tier(monkeypatch, enforced)
    metadata = f"pid={os.getpid()} op=test\n"
    fd = acquire_exclusive_file_lock(path, metadata=metadata, owner_aware_stale=owner_aware, timeout_sec=0)
    assert fd is not None
    try:
        assert path.read_text(encoding="utf-8") == metadata
    finally:
        release_exclusive_file_lock(path, fd)


@pytest.mark.skipif(platform.IS_WINDOWS, reason="recovery unlinks under the POSIX flock")
def test_the_marker_keeps_pid_first_and_the_legacy_target_tail_exact(tmp_path, monkeypatch):
    """The marker rides between ``pid=`` and the rest of the stamp, so the UNCHANGED legacy
    reader of record locks still parses an exact ``target`` tail — even one far past the probe's
    512-byte head — and recovery still finds the marker inside that bounded head."""
    from ouroboros.subagent_worktrees import _lock_holder

    monkeypatch.setattr(platform, "pid_is_alive", lambda pid: True)
    target = " ".join(["kept tail with spaces"] * 40)  # a target far longer than the probe head
    metadata = f"pid={os.getpid()} task=t op=recreate since=2026-11-30 target={target}\n"
    lock_path = tmp_path / "state" / "record.lock"
    fd = acquire_exclusive_file_lock(lock_path, metadata=metadata, owner_aware_stale=True, timeout_sec=0)
    assert fd is not None
    try:
        stamp = lock_path.read_text(encoding="utf-8")
        assert stamp.startswith(f"pid={os.getpid()} ouroboros_flock=won ")  # marker after pid
        assert stamp.endswith(f"target={target}\n") and "op=recreate" in stamp.split()
        holder = _lock_holder(lock_path)  # the UNCHANGED legacy reader of record locks
        assert holder["pid"] == str(os.getpid()) and holder["op"] == "recreate" and holder["task"] == "t"
        assert holder["target"] == target
        assert acquire_exclusive_file_lock(lock_path, metadata=metadata, owner_aware_stale=True,
                                           timeout_sec=0, stale_sec=600) is None  # a live hold stands
    finally:
        os.close(fd)  # the marked sidecar remains, as after a crash
    recovered = acquire_exclusive_file_lock(lock_path, metadata=metadata, owner_aware_stale=True,
                                            timeout_sec=0, stale_sec=600)
    assert recovered is not None  # a long target does not hide the marker in the bounded head
    release_exclusive_file_lock(lock_path, recovered)


def test_legacy_owner_pid_comes_from_header_not_target(tmp_path, monkeypatch):
    from ouroboros.subagent_worktrees import _lock_holder

    path = tmp_path / "state.lock"
    pid = os.getpid()
    target = str(tmp_path / "notes pid=7 archive")
    stamp = f"pid={pid} task=t op=read since=2026-11-30 target={target}\n"
    path.write_text(stamp, encoding="utf-8")
    os.utime(path, (0.0, 0.0))
    seen = []

    def alive(observed_pid):
        seen.append(observed_pid)
        return True

    monkeypatch.setattr(platform, "pid_is_alive", alive)
    assert acquire_exclusive_file_lock(path, owner_aware_stale=True, timeout_sec=0) is None
    assert seen == [pid]
    assert path.read_text(encoding="utf-8") == stamp
    assert _lock_holder(path) == {
        "pid": str(pid), "task": "t", "op": "read", "since": "2026-11-30", "target": target,
    }


@pytest.mark.skipif(platform.IS_WINDOWS, reason="the completion stamp is a POSIX flock record")
@pytest.mark.parametrize(("writes", "complete"), [
    pytest.param((5, 7, "rest"), True, id="short-header-then-complete"),
    pytest.param((-1, "rest"), True, id="short-tail-then-complete"),
    pytest.param((5, 0), False, id="short-then-zero"),
    pytest.param((5, None), False, id="short-then-refused"),
    pytest.param((0,), False, id="zero"),
    pytest.param((None,), False, id="refused"),
])
def test_initial_stamp_earns_marker_only_after_all_bytes_are_written(tmp_path, monkeypatch, writes, complete):
    path = tmp_path / "state.lock"
    _tier(monkeypatch, True)
    metadata = f"pid={os.getpid()} op=test\n"
    initial = f"pid={os.getpid()} ouroboros_flock=... op=test\n".encode()
    write = os.write
    pwrite = os.pwrite
    flock = platform.file_lock_exclusive_nb
    pending = iter(writes)
    initial_calls = []
    marker_calls = []
    before_hold = []

    def initial_write(fd, stamp):
        sidecar = platform._lock_identity(path)[:2]
        if not sidecar or platform._lock_identity(fd)[:2] != sidecar:
            return write(fd, stamp)
        initial_calls.append(stamp)
        step = next(pending)
        if step is None:
            raise OSError(errno.EIO, "initial stamp write refused")
        if step == 0:
            return 0
        return write(fd, stamp if step == "rest" else stamp[:step])

    def observe_marker(fd, data, offset):
        marker_calls.append(data)
        return pwrite(fd, data, offset)

    def observe_hold(fd):
        before_hold.append(path.read_bytes())
        flock(fd)

    with monkeypatch.context() as io:
        io.setattr(os, "write", initial_write)
        io.setattr(os, "pwrite", observe_marker)
        io.setattr(platform, "file_lock_exclusive_nb", observe_hold)
        fd = acquire_exclusive_file_lock(path, metadata=metadata, owner_aware_stale=True, timeout_sec=0)
    assert fd is not None  # metadata failure must not revoke the verified hold
    try:
        remaining = initial
        for data, step in zip(initial_calls, writes, strict=True):
            assert data == remaining
            if step == "rest":
                remaining = b""
            elif step is not None:
                remaining = remaining[len(remaining[:step]):]
        prefix = initial[:len(initial) - len(remaining)]
        assert before_hold == [prefix]
        if complete:
            assert marker_calls == [b"ouroboros_flock=won"]
            assert path.read_bytes() == f"pid={os.getpid()} ouroboros_flock=won op=test\n".encode()
        else:
            assert marker_calls == []
            assert path.read_bytes() == prefix
        assert platform._lock_identity(fd)[:2] == platform._lock_identity(path)[:2]
    finally:
        release_exclusive_file_lock(path, fd)


@pytest.mark.skipif(platform.IS_WINDOWS, reason="the marker slot is a POSIX flock record")
def test_a_refused_or_short_marker_fill_leaves_the_lock_held_but_unmarked(tmp_path, monkeypatch):
    """No completion without the whole token: a refused or partial fill of the slot never spells
    ``won``, so a live reused PID keeps holding the lock exactly like an unmarked one — the
    fill's failure never claims the acquisition a future reclaimer would trust."""
    real_pwrite = os.pwrite
    monkeypatch.setattr(platform, "pid_is_alive", lambda pid: True)

    def refused(fd, data, offset):
        raise OSError(errno.EIO, "marker fill refused")

    def partial(fd, data, offset):  # a short fill: the placeholder keeps two of its dots
        return real_pwrite(fd, data[:17], offset)

    for fill in (refused, partial):
        path = tmp_path / "state.lock"
        with monkeypatch.context() as short:
            short.setattr(os, "pwrite", fill)
            fd = acquire_exclusive_file_lock(path, metadata=f"pid={os.getpid()} op=test\n",
                                             owner_aware_stale=True, timeout_sec=0)
        assert fd is not None  # the acquisition itself never depends on the marker
        os.close(fd)  # the hold ends; the sidecar remains, its PID reused-looking but alive
        assert path.read_text(encoding="utf-8").split()[1] != "ouroboros_flock=won"
        assert acquire_exclusive_file_lock(path, owner_aware_stale=True, timeout_sec=0,
                                           stale_sec=600) is None  # unmarked: a live PID still holds
        path.unlink()  # hand repair ends this case; the next fill writes a fresh file
