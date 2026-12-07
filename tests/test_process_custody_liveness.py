"""A dead service leader is not a writer; its living group members still are."""

import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from ouroboros import process_containment, process_custody
from ouroboros.platform_layer import force_kill_pid


@pytest.mark.parametrize("states,expected", [
    ("123 Z\n123 Z+\n", False),
    ("123 Z\n123 S\n", True),
    ("123 D\n", True),
    ("123 T\n", True),
    ("123\n", True),
    ("999 S\n", True),
])
def test_service_group_liveness_inspects_every_member(monkeypatch, states, expected):
    monkeypatch.setattr(process_containment._pl, "process_group_is_alive", lambda _: True)
    monkeypatch.setattr(process_containment.subprocess, "run", lambda *_a, **_k: SimpleNamespace(
        returncode=0, stdout=states))
    assert process_containment.process_group_has_live_members(123) is expected


def test_unreadable_service_group_is_not_proven_quiet(monkeypatch):
    monkeypatch.setattr(process_containment._pl, "process_group_is_alive", lambda _: True)
    monkeypatch.setattr(process_containment.subprocess, "run", lambda *_a, **_k: SimpleNamespace(
        returncode=1, stdout=""))
    assert process_containment.process_group_has_live_members(123) is True


@pytest.mark.serial
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux waitid WNOWAIT zombie fixture")
@pytest.mark.parametrize("live_child", [False, True])
def test_update_quiesces_zombie_leader_without_losing_live_child(tmp_path, live_child):
    script = (
        "import subprocess,sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL) if sys.argv[1] == 'yes' else None\n"
        "print(child.pid if child else 0, flush=True)\n"
        "sys.stdin.read()\n"
    )
    leader = process_custody.spawn_supervised(
        [sys.executable, "-c", script, "yes" if live_child else "no"],
        drive_root=tmp_path, purpose="service:zombie-fixture", scope="session",
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    child_pid = 0
    try:
        child_pid = int(leader.stdout.readline())
        leader.stdin.close()
        # Wait for EXIT without reaping: no timing guess, and the OS table
        # deliberately still contains the zombie that used to block updates.
        os.waitid(os.P_PID, leader.pid, os.WEXITED | os.WNOWAIT)
        assert process_containment.pid_is_zombie(leader.pid)
        assert process_containment.process_group_has_live_members(leader.pid) is live_child
        assert process_custody.quiesce_custodied_services(tmp_path) == (True, [])
        assert process_custody._read_ledger(tmp_path) == []
        assert not process_containment.process_group_has_live_members(leader.pid)
    finally:
        if child_pid:
            force_kill_pid(child_pid)
        if not leader.stdin.closed:
            leader.stdin.close()
        leader.wait(timeout=10)
        leader.stdout.close()


def test_same_generation_zombie_record_is_pruned(monkeypatch, tmp_path):
    entry = {"pid": 123, "pgid": 123, "purpose": "service:exited", "scope": "session",
             "session_id": process_custody.current_custody_session_id()}
    assert process_custody.append_jsonl(process_custody.ledger_path(tmp_path), entry)
    monkeypatch.setattr(process_custody, "pid_is_alive", lambda _: True)
    monkeypatch.setattr(process_custody, "pid_is_zombie", lambda _: True)
    monkeypatch.setattr(process_custody, "process_group_has_live_members", lambda _: False)
    survivors = []
    monkeypatch.setattr(process_custody, "_rewrite_ledger", lambda _, rows, **_kw: survivors.extend(rows))
    assert process_custody.reap_orphaned_processes(tmp_path) == []
    assert survivors == []


@pytest.mark.parametrize("live_or_unknown", [False, True])
def test_test_group_cleanup_requires_positive_quiet_census(monkeypatch, live_or_unknown):
    from ouroboros import platform_layer
    from tests._shared import reap_test_process_group

    signals, waits, inspected = [], [], []
    # The existing best-effort primitive has no success result, including on
    # EPERM. Model that contract without replacing the host's os.killpg.
    monkeypatch.setattr(platform_layer, "kill_process_group_id", signals.append)
    def census(pgid):
        inspected.append(pgid)
        return live_or_unknown
    monkeypatch.setattr(process_containment, "process_group_has_live_members", census)
    supervisor = SimpleNamespace(pid=123, wait=lambda **kw: waits.append(kw))
    if live_or_unknown:
        with pytest.raises(AssertionError, match="live or unknown members"):
            reap_test_process_group(supervisor, timeout_sec=0)
    else:
        reap_test_process_group(supervisor, timeout_sec=0)
    assert signals == inspected == [123]
    assert waits == [{"timeout": 0}]


@pytest.mark.serial
@pytest.mark.skipif(os.name == "nt", reason="test-owned POSIX process group")
def test_test_group_cleanup_reaps_live_helper(tmp_path):
    from tests._shared import reap_test_process_group

    # The helper shares the new session/group but is not our direct child.
    script = (
        "import subprocess,sys,time\n"
        "helper=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])\n"
        "print(helper.pid,flush=True)\n"
        "time.sleep(60)\n"
    )
    supervisor = subprocess.Popen([sys.executable, "-c", script], start_new_session=True,
                                  stdout=subprocess.PIPE, text=True)
    try:
        helper_pid = int(supervisor.stdout.readline())
        assert process_containment.process_group_has_live_members(supervisor.pid)
        reap_test_process_group(supervisor)
        assert not process_containment.process_group_has_live_members(supervisor.pid)
        assert not process_custody.pid_is_alive(helper_pid) or process_containment.pid_is_zombie(helper_pid)
    finally:
        reap_test_process_group(supervisor)
        supervisor.stdout.close()


def test_platform_process_group_id_distinguishes_gone_denied_and_pid_is_zombie_threads(monkeypatch):
    import io
    from ouroboros import platform_layer

    gone, denied = object(), object()
    monkeypatch.setattr(platform_layer, "IS_WINDOWS", False)
    monkeypatch.setattr(platform_layer.os, "getpgid", lambda _pid: 4242, raising=False)
    assert platform_layer.process_group_id(7, gone=gone, denied=denied) == 4242
    monkeypatch.setattr(platform_layer.os, "getpgid", lambda _pid: (_ for _ in ()).throw(ProcessLookupError()), raising=False)
    assert platform_layer.process_group_id(7, gone=gone, denied=denied) is gone
    assert platform_layer.process_group_id(7) == 0
    monkeypatch.setattr(platform_layer.os, "getpgid", lambda _pid: (_ for _ in ()).throw(PermissionError()), raising=False)
    assert platform_layer.process_group_id(7, gone=gone, denied=denied) is denied
    assert platform_layer.process_group_id(7) == 0
    monkeypatch.setattr(platform_layer, "IS_WINDOWS", True)
    assert platform_layer.process_group_id(7, gone=gone, denied=denied) is gone

    # pid_is_zombie shares multi-thread zombie interpretation with the Linux group census
    monkeypatch.setattr(platform_layer, "IS_WINDOWS", False)
    monkeypatch.setattr(process_containment.os.path, "isdir", lambda path: True if path == "/proc" else os.path.isdir(path))
    middle = " ".join(["0"] * 13)
    two_threads = f"101 (t) Z 1 101 101 {middle} 2".encode()
    one_thread = f"101 (t) Z 1 101 101 {middle} 1".encode()
    monkeypatch.setattr(process_containment, "open", lambda *_a, **_k: io.BytesIO(two_threads), raising=False)
    assert process_containment.pid_is_zombie(101) is False
    monkeypatch.setattr(process_containment, "open", lambda *_a, **_k: io.BytesIO(one_thread), raising=False)
    assert process_containment.pid_is_zombie(101) is True


@pytest.mark.parametrize("rows,expected,expected_reads", [
    pytest.param({"10": ("Z", 10, 1), "50": ("S", 50, 1), "90": "gone"}, "ended", ["10"], id="foreign-and-gone-skipped"),
    pytest.param({"10": ("Z", 10, 2)}, "live", ["10"], id="multithread-zombie-leader-is-live"),
    pytest.param({"10": ("Z", 10, 1), "11": ("S", 10, 1), "90": "denied"}, "live", ["10", "11"], id="live-witness-beats-denied"),
    pytest.param({"10": ("Z", 10, 1), "90": "denied"}, "unknown", ["10"], id="denied-getpgid-blocks-ended"),
    pytest.param({"10": ("Z", 10, 1), "11": ("stat_gone", 10)}, "unknown", ["10", "11"], id="member-vanish-mid-read-blocks-ended"),
    pytest.param({"10": ("Z", 10, 1, 99)}, "unknown", ["10"], id="pgid-change-mid-read-blocks-ended"),
    pytest.param({"10": ("malformed", 10)}, "unknown", ["10"], id="malformed-stat-blocks-ended"),
    pytest.param({}, "unknown", [], id="empty-proc-while-group-alive-stays-unknown"),
])
def test_process_group_state_proc_prefilters_getpgid_and_handles_multithread_zombies(
    monkeypatch, rows, expected, expected_reads,
):
    import io
    from ouroboros import platform_layer

    real_isdir, real_listdir = process_containment.os.path.isdir, process_containment.os.listdir
    reads = []
    monkeypatch.setattr(platform_layer, "IS_WINDOWS", False)
    monkeypatch.setattr(platform_layer, "process_group_is_alive", lambda _pgid: True)
    monkeypatch.setattr(process_containment.os.path, "isdir", lambda path: True if path == "/proc" else real_isdir(path))
    monkeypatch.setattr(process_containment.os, "listdir", lambda path: list(rows) if path == "/proc" else real_listdir(path))

    def fake_pgid(pid, *, gone=0, denied=0):
        row = rows.get(str(pid))
        if row is None or row == "gone":
            return gone
        if row == "denied":
            return denied
        return row[1]

    def fake_open(path, *_a, **_k):
        name = str(path).split("/")[2]
        reads.append(name)
        row = rows[name]
        if row[0] == "stat_gone":
            raise FileNotFoundError(path)
        if row[0] == "malformed":
            return io.BytesIO(b"malformed")
        state, group = row[0], row[1]
        threads = row[2] if len(row) > 2 else 1
        stat_group = row[3] if len(row) > 3 else group
        middle = " ".join(["0"] * 13)
        return io.BytesIO(f"{name} (name )) {state} 1 {stat_group} {stat_group} {middle} {threads}".encode())

    monkeypatch.setattr(platform_layer, "process_group_id", fake_pgid)
    monkeypatch.setattr(process_containment, "open", fake_open, raising=False)
    assert process_containment.process_group_state(10, allow_subprocess=False) == expected
    assert reads == expected_reads


def test_process_group_state_dead_group_short_circuits_without_listing_proc(monkeypatch):
    from ouroboros import platform_layer

    monkeypatch.setattr(platform_layer, "process_group_is_alive", lambda _pgid: False)
    monkeypatch.setattr(
        process_containment.os, "listdir",
        lambda path: pytest.fail("dead group must not list /proc") if path == "/proc" else os.listdir(path),
    )
    assert process_containment.process_group_state(999999, allow_subprocess=False) == "ended"
