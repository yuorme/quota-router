import errno
import json
import multiprocessing
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from conftest import NOW
from quota_router.jobs import (
    JobLogError,
    default_jobs_path,
    log_end,
    log_start,
    read_jobs,
    running_counts,
    window_deltas,
)
from quota_router.model import ProviderReport, Status, Window, unknown

RESET = datetime(2026, 12, 12, tzinfo=UTC)


def report(used: float, resets_at=RESET, provider="codex") -> ProviderReport:
    w = Window("weekly", used, resets_at, "test", NOW, group="codex")
    return ProviderReport(provider, Status.OK, "test", observed_at=NOW, windows=(w,))


def test_default_path_follows_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert default_jobs_path() == tmp_path / "quota-router" / "jobs.jsonl"
    monkeypatch.delenv("XDG_STATE_HOME")
    assert str(default_jobs_path()).endswith(".local/state/quota-router/jobs.jsonl")


def test_start_end_round_trip(tmp_path):
    path = tmp_path / "jobs.jsonl"
    start = log_start(path, report=report(40), model="m", role="coder", now=NOW, job_id="j1")
    assert start["windows"][0]["used_percent"] == 40
    end = log_end(path, "j1", report=report(43.5), now=NOW + timedelta(hours=1), tokens=1200)
    assert end["deltas"] == [{"name": "weekly", "group": "codex", "delta": 3.5}]
    (job,) = read_jobs(path)
    assert (job.id, job.provider, job.model, job.role, job.tokens) == ("j1", "codex", "m", "coder", 1200)
    assert job.ended_at == NOW + timedelta(hours=1)
    assert not job.running(NOW + timedelta(hours=2))


def test_generated_ids_are_unique(tmp_path):
    path = tmp_path / "jobs.jsonl"
    a = log_start(path, report=report(1), model="m", role="r", now=NOW)["id"]
    b = log_start(path, report=report(1), model="m", role="r", now=NOW)["id"]
    assert a != b and a.startswith("20261210T190324Z-")


def test_delta_is_null_across_a_reset():
    start = [{"name": "weekly", "group": "codex", "used_percent": 90, "resets_at": "2026-12-12T00:00:00Z"}]
    end = [
        {"name": "weekly", "group": "codex", "used_percent": 2, "resets_at": "2026-12-19T00:00:00Z"},
        {"name": "five_hour", "group": "codex", "used_percent": 2, "resets_at": "2026-12-12T00:00:00Z"},
    ]
    assert [d["delta"] for d in window_deltas(start, end)] == [None, None]


def test_unknown_report_logs_empty_windows(tmp_path):
    path = tmp_path / "jobs.jsonl"
    rec = log_start(path, report=unknown("claude", "x", "no file"), model="opus", role="r", now=NOW)
    assert rec["status"] == "unknown" and rec["windows"] == []


def test_running_counts_ignore_ended_and_stale_starts(tmp_path):
    path = tmp_path / "jobs.jsonl"
    log_start(path, report=report(1), model="m", role="r", now=NOW - timedelta(hours=25), job_id="old")
    log_start(path, report=report(1), model="m", role="r", now=NOW - timedelta(hours=23), job_id="live")
    log_start(path, report=report(1), model="m", role="r", now=NOW, job_id="done")
    log_end(path, "done", report=report(2), now=NOW, tokens=None)
    log_start(path, report=report(1, provider="gemini"), model="n", role="r", now=NOW, job_id="g")
    assert running_counts(read_jobs(path), NOW) == {"codex": 1, "gemini": 1}


def test_start_with_duplicate_id_is_an_error(tmp_path):
    path = tmp_path / "jobs.jsonl"
    log_start(path, report=report(1), model="m", role="r", now=NOW, job_id="j1")
    with pytest.raises(JobLogError, match="already in the log"):
        log_start(path, report=report(1), model="m", role="r", now=NOW, job_id="j1")


def test_end_errors(tmp_path):
    path = tmp_path / "jobs.jsonl"
    with pytest.raises(JobLogError, match="no job nope"):
        log_end(path, "nope", report=report(1), now=NOW, tokens=None)
    log_start(path, report=report(1), model="m", role="r", now=NOW, job_id="j1")
    with pytest.raises(JobLogError, match="ran on codex, not gemini"):
        log_end(path, "j1", report=report(1, provider="gemini"), now=NOW, tokens=None)
    log_end(path, "j1", report=report(1), now=NOW, tokens=None)
    with pytest.raises(JobLogError, match="already ended"):
        log_end(path, "j1", report=report(1), now=NOW, tokens=None)


START = {
    "event": "start",
    "id": "a",
    "at": "2026-12-10T00:00:00Z",
    "provider": "codex",
    "model": "m",
    "role": "r",
    "status": "ok",
    "windows": [{"name": "weekly", "group": "codex", "used_percent": 1, "resets_at": "2026-12-12T00:00:00Z"}],
}
END = {
    "event": "end",
    "id": "a",
    "at": "2026-12-10T01:00:00Z",
    "tokens": 5,
    "status": "ok",
    "windows": [],
    "deltas": [{"name": "weekly", "group": "codex", "delta": 0.5}],
}


def line(**changes) -> str:
    base = END if changes.pop("end", False) else START
    return json.dumps({**base, **changes})


@pytest.mark.parametrize(
    ("lines", "needle"),
    [
        (["not json"], ":1: not JSON"),
        (["[]"], ":1: expected an object"),
        (['{"event": "start", "id": "a"}'], ":1: missing at, model, provider, role, status, windows"),
        ([line(at="x")], ":1: bad time"),
        ([line(at="2026-12-10T00:00:00")], "no UTC offset"),
        ([line(at="0001-01-01T00:00:00+01:00")], "out of range"),
        ([line(provider="codeX")], "unknown provider 'codeX'"),
        ([line(model="")], "model must be a non-empty string"),
        ([line(windows=True)], "windows must be a list"),
        ([line(windows=[None])], "windows[0] must be an object"),
        ([line(windows=[{"name": "w"}])], "windows[0]: missing group, resets_at, used_percent"),
        ([line(windows=[{**START["windows"][0], "used_percent": 101}])], "used_percent must be"),
        ([line(windows=[{**START["windows"][0], "used_percent": "1"}])], "used_percent must be"),
        ([line(windows=[{**START["windows"][0], "group": 3}])], "group must be a string or null"),
        ([line(extra=1)], "unknown key extra"),
        ([line(end=True)], ":1: end for unknown job a"),
        ([line(), line(end=True, tokens=True)], ":2: tokens must be"),
        ([line(), line(end=True, deltas=[None])], ":2: deltas[0] must be an object"),
        ([line(), line(end=True, deltas=[{"name": "w", "group": None, "delta": "x"}])], "delta must be a finite"),
        ([line(), line()], ":2: job a started twice"),
        ([line(), line(end=True), line(end=True, tokens=9)], ":3: job a ended twice"),
        ([line(event="pause")], "event must be start or end"),
    ],
)
def test_malformed_log_is_an_error(tmp_path, lines, needle):
    path = tmp_path / "jobs.jsonl"
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(JobLogError, match=re.escape(needle)):
        read_jobs(path)


def test_valid_records_read_back(tmp_path):
    path = tmp_path / "jobs.jsonl"
    path.write_text(line() + "\n" + line(end=True) + "\n")
    (job,) = read_jobs(path)
    assert (job.tokens, job.deltas[0]["delta"]) == (5, 0.5)


def test_append_after_a_final_line_without_newline(tmp_path):
    # B8: the reader accepts a last line without LF; the next append must not join onto it.
    path = tmp_path / "jobs.jsonl"
    path.write_text(line())
    log_end(path, "a", report=report(2), now=NOW, tokens=None)
    (job,) = read_jobs(path)
    assert job.ended_at == NOW


def test_invalid_record_is_never_written(tmp_path):
    # B9: what the reader would reject is rejected before appending (and no file is created).
    path = tmp_path / "jobs.jsonl"
    with pytest.raises(JobLogError, match="model must be a non-empty string"):
        log_start(path, report=report(1), model="", role="r", now=NOW)
    assert not path.exists()


def _start_in_child(path: str, job_id: str, barrier) -> str:
    barrier.wait()
    try:
        log_start(Path(path), report=report(1), model="m", role="r", now=NOW, job_id=job_id)
        return "ok"
    except JobLogError as e:
        return str(e)


def _end_in_child(path: str, tokens: int, barrier) -> str:
    barrier.wait()
    try:
        log_end(Path(path), "j1", report=report(2), now=NOW, tokens=tokens)
        return "ok"
    except JobLogError as e:
        return str(e)


def test_concurrent_starts_with_one_id_admit_one(tmp_path):
    # B8: two processes race on the same explicit id; exactly one wins and the log stays readable.
    path = tmp_path / "jobs.jsonl"
    ctx = multiprocessing.get_context("spawn")
    with ctx.Manager() as manager, ctx.Pool(2) as pool:
        barrier = manager.Barrier(2)
        results = pool.starmap(_start_in_child, [(str(path), "j1", barrier)] * 2)
    assert sorted(results) == ["job id j1 is already in the log", "ok"]
    assert [j.id for j in read_jobs(path)] == ["j1"]


def test_concurrent_ends_admit_one(tmp_path):
    path = tmp_path / "jobs.jsonl"
    log_start(path, report=report(1), model="m", role="r", now=NOW, job_id="j1")
    ctx = multiprocessing.get_context("spawn")
    with ctx.Manager() as manager, ctx.Pool(2) as pool:
        barrier = manager.Barrier(2)
        results = pool.starmap(_end_in_child, [(str(path), 1, barrier), (str(path), 2, barrier)])
    assert results.count("ok") == 1 and "already ended" in "".join(results)
    (job,) = read_jobs(path)
    assert job.tokens in (1, 2)


def test_log_lines_are_compact_json(tmp_path):
    path = tmp_path / "jobs.jsonl"
    log_start(path, report=report(1), model="m", role="r", now=NOW, job_id="j1")
    (line,) = path.read_text().splitlines()
    assert json.loads(line)["event"] == "start"


def _short_then_fail(real_write, fail_errno):
    calls = []

    def write(fd, data):
        calls.append(len(data))
        if len(calls) == 1:
            return real_write(fd, bytes(data[:40]))  # a short write: only part of the record lands
        raise OSError(fail_errno, os.strerror(fail_errno))

    return write


@pytest.mark.parametrize("fail_errno", [errno.EFBIG, errno.ENOSPC])
def test_failed_append_is_rolled_back(tmp_path, monkeypatch, fail_errno):
    # Verdict 3 #5: a partial record must not stay in the log and make every later read fail.
    path = tmp_path / "jobs.jsonl"
    log_start(path, report=report(1), model="m", role="r", now=NOW, job_id="j1")
    before = path.read_bytes()
    monkeypatch.setattr("quota_router.jobs.os.write", _short_then_fail(os.write, fail_errno))
    with pytest.raises(
        JobLogError, match=f"append failed \\({errno.errorcode[fail_errno]}\\); the log is unchanged"
    ):
        log_end(path, "j1", report=report(2), now=NOW, tokens=None)
    assert path.read_bytes() == before
    monkeypatch.undo()
    log_end(path, "j1", report=report(2), now=NOW, tokens=None)
    (job,) = read_jobs(path)
    assert job.ended_at == NOW


def test_failed_fsync_is_rolled_back(tmp_path, monkeypatch):
    path = tmp_path / "jobs.jsonl"
    log_start(path, report=report(1), model="m", role="r", now=NOW, job_id="j1")
    before = path.read_bytes()

    def fsync(fd):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr("quota_router.jobs.os.fsync", fsync)
    with pytest.raises(JobLogError, match=r"append failed \(EIO\)"):
        log_start(path, report=report(1), model="m", role="r", now=NOW, job_id="j2")
    assert path.read_bytes() == before
