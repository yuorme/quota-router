"""The subprocess runners, exercised with the Python interpreter itself (never a vendor CLI)."""

import sys

from quota_router.sensors._proc import run_command, run_until

PY = sys.executable


def test_run_command_captures_output_and_exit_code():
    r = run_command([PY, "-c", "import sys; print('hi'); sys.exit(4)"], timeout=10)
    assert (r.returncode, r.stdout.strip(), r.error) == (4, b"hi", None)


def test_run_command_timeout():
    r = run_command([PY, "-c", "import time; time.sleep(5)"], timeout=0.3)
    assert r.error and "timed out" in r.error


def test_run_command_missing_binary():
    r = run_command(["/nonexistent/binary"], timeout=1)
    assert r.error and "could not run" in r.error


ECHO_SERVER = "import sys\nfor line in sys.stdin:\n    print('got ' + line.strip(), flush=True)\n"


def test_run_until_stops_at_matching_line_with_stdin_open():
    r = run_until([PY, "-c", ECHO_SERVER], [b"a", b"b", b"c"], lambda line: b"got b" in line, timeout=10)
    assert r.error is None
    assert r.stdout.splitlines() == [b"got a", b"got b"]


def test_run_until_times_out_when_no_reply():
    r = run_until([PY, "-c", "import time; time.sleep(5)"], [b"x"], lambda line: True, timeout=0.3)
    assert r.error and "timed out" in r.error


def test_run_until_reports_early_exit():
    r = run_until([PY, "-c", "print('bye')"], [b"x"], lambda line: False, timeout=10)
    assert r.error == "server closed stdout before replying"
    assert r.stdout == b"bye\n"


def _alive(pid: int) -> bool:
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


SPAWN = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],\n"
    "                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "open(sys.argv[1], 'w').write(str(child.pid))\n"
    "{tail}\n"
)


def _child_pid(path) -> int:
    import time

    for _ in range(50):
        if path.exists() and path.read_text():
            return int(path.read_text())
        time.sleep(0.05)
    raise AssertionError("child pid not written")


def test_run_until_kills_descendants_on_timeout(tmp_path):  # B9
    pidfile = tmp_path / "pid"
    argv = [PY, "-c", SPAWN.format(tail="time.sleep(30)"), str(pidfile)]
    r = run_until(argv, [b"x"], lambda line: False, timeout=1)
    assert r.error and "timed out" in r.error
    pid = _child_pid(pidfile)
    import time

    time.sleep(0.2)
    assert not _alive(pid)


def test_run_command_kills_descendants_after_exit(tmp_path):  # B9
    pidfile = tmp_path / "pid"
    r = run_command([PY, "-c", SPAWN.format(tail=""), str(pidfile)], timeout=10)
    assert r.error is None
    pid = _child_pid(pidfile)
    import time

    time.sleep(0.2)
    assert not _alive(pid)
