"""runner.worker: a task or a setup command that goes wrong costs that assignment, not the worker."""
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from runner import worker  # noqa: E402


@pytest.fixture
def ctx():
    logs = []
    c = worker.Ctx(SimpleNamespace(hub="http://hub", job_index=0, total_jobs=1, max_hours=1, dry_run=False), logs.append)
    c.logs = logs
    return c


def ends(pid):
    """True when this process is gone, or dead and not yet reaped, within 5 s."""
    for _ in range(50):
        try:
            if Path(f"/proc/{pid}/stat").read_text().split(") ")[1][0] == "Z":
                return True
        except OSError:
            return True
        time.sleep(0.1)
    return False


@pytest.mark.parametrize("session", ["", "setsid "], ids=["same group", "own session"])
def test_a_process_the_task_left_behind_does_not_hold_the_worker(tmp_path, monkeypatch, capfd, ctx, session):
    monkeypatch.setattr(worker, "LEFTOVER_S", 0.5)
    t = time.monotonic()
    assert ctx.run(["bash", "-c", f"{session}sleep 20 & echo $! > pid; echo last line; exit 3"], tmp_path, {}, 1) == 3
    assert time.monotonic() - t < 15 and "  | last line" in capfd.readouterr().out
    assert any("left a process behind" in x for x in ctx.logs)
    pid = (tmp_path / "pid").read_text().strip()
    if session:
        subprocess.run(["kill", pid], capture_output=True)           # out of the worker's reach: only not waited for
    else:
        assert ends(pid)


def test_output_that_comes_soon_after_the_task_ended_is_kept(tmp_path, capfd, ctx):
    assert ctx.run(["bash", "-c", "(sleep 1; echo late) & exit 0"], tmp_path, {}, 1) == 0
    assert "  | late" in capfd.readouterr().out and not any("left a process" in x for x in ctx.logs)


def test_the_time_limit_still_stops_a_task(tmp_path, monkeypatch, ctx):
    monkeypatch.setattr(worker, "GRACE_MINUTES", 0)
    t = time.monotonic()
    assert ctx.run([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path, {}, 0.01) != 0
    assert time.monotonic() - t < 15 and any("time limit" in x for x in ctx.logs)


@pytest.mark.parametrize("cmd,env", [(["no-such-command"], {}), (["true"], {"X": "a\0b"})])
def test_a_command_that_cannot_start_is_a_failed_task(tmp_path, ctx, cmd, env):
    assert ctx.run(cmd, tmp_path, env, 1) == 127
    assert any("could not start" in x for x in ctx.logs)


def test_a_slow_or_missing_setup_command_is_a_failed_one(tmp_path):
    t = time.monotonic()
    r = worker._call(["bash", "-c", "sleep 20 & echo $! > pid; wait"], 1, cwd=tmp_path)
    assert r.returncode and "1 s" in r.stderr and time.monotonic() - t < 10
    assert ends((tmp_path / "pid").read_text().strip())                     # its own children are stopped too
    assert worker._call(["no-such-command"], 1).returncode
    assert worker._call(["bash", "-c", r"printf '\xff'; exit 4"], 9).returncode == 4      # output that is not UTF-8


def test_a_git_that_is_too_slow_can_remove_its_lock_files(tmp_path):
    """git does that on SIGTERM. A shallow.lock that stays makes every later fetch of the checkout fail."""
    r = worker._call(["bash", "-c", "trap 'rm x.lock; exit 1' TERM; touch x.lock; sleep 20 & wait"], 1, cwd=tmp_path)
    assert r.returncode == 124 and not (tmp_path / "x.lock").exists()


def test_a_clone_that_takes_too_long_leaves_nothing_behind(tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "git"
    fake.parent.mkdir()
    fake.write_text('#!/bin/bash\nmkdir -p "${@: -1}/.git"\nsleep 20\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:/usr/bin:/bin")
    monkeypatch.setattr(worker, "GIT_TIMEOUT_S", 1)
    logs = []
    assert worker.ensure_family("fam", tmp_path / "families", logs.append) is None
    assert "could not clone" in logs[0] and not (tmp_path / "families/fam/src").exists()


def test_a_dead_proxy_stops_the_task_before_it_fails_every_item(tmp_path, monkeypatch, ctx):
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]                      # nothing listens there
    asked = []
    ctx.pool = SimpleNamespace(call=lambda method, path, body, retries=4: asked.append((path, body)) or {"ok": False})
    ctx.worker_name = "r/1"
    (tmp_path / "t.py").write_text("""
import os, socket, time, urllib.parse
p = urllib.parse.urlsplit(os.environ["HTTP_PROXY"])
for i in range(200):
    s = socket.create_connection((p.hostname, p.port)); s.recv(1); s.close(); time.sleep(0.1)
""")
    work = {"task": "t", "project": "p", "proxy": {"url": f"http://u:secret@127.0.0.1:{port}", "label": "in-01"}}
    t = time.monotonic()
    assert worker.run_task(work, ctx, {"tasks": {"t": ["python", "t.py"]}}, tmp_path) != 0
    assert ctx.proxy_dead and time.monotonic() - t < 10
    assert asked[0] == ("/api/v1/proxy/report", {"label": "in-01", "worker": "r/1"}) and "secret" not in str(ctx.logs)


def test_the_hub_hears_how_the_last_task_ended(tmp_path, monkeypatch):
    (tmp_path / "scrape.json").write_text('{"family": "f", "tasks": {"bad": ["bash", "-c", "echo; echo boom http://u:pw@h/x; exit 3"], "good": ["true"]}}')
    asks, logs = [], []

    class Pool:
        def __init__(self, hub):
            self.reason, self.last = "", {}

        def assign(self, family, job_index=0, total_jobs=1, worker="", **last):
            asks.append(last)
            if len(asks) < 4:
                return {"family": "f", "project": "p", "task": ["bad", "nope", "good"][len(asks) - 1]}
            self.reason, self.last = ("wait" if len(asks) == 4 else "done"), {"detail": "bucket b is full"}
    monkeypatch.setattr(worker, "PoolClient", Pool)
    monkeypatch.setattr(worker, "_sleep", lambda s, ctx: None)
    monkeypatch.setattr(worker, "refetch_family", lambda ctx, manifest, task, log: manifest)
    monkeypatch.setattr(worker.signal, "signal", lambda *a: None)
    monkeypatch.setattr("builtins.print", lambda *a, **kw: logs.append(" ".join(map(str, a))))
    assert worker.main(["--family", "f", "--family-dir", str(tmp_path)]) == 0
    assert asks == [{}, {"exit_code": 3, "error": "boom http://***@h/x"}, {"exit_code": 2, "error": "no command for task 'nope' in scrape.json"},
                    {"exit_code": 0, "error": ""}, {}]
    assert any("no work yet (bucket b is full)" in x for x in logs)
