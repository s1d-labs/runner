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
