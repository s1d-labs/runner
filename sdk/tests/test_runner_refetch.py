"""runner.worker (runner mode): a task added to the family after the job's checkout is found by fetching the family again."""
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from runner import worker  # noqa: E402


def git(*a, cwd):
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=cwd, check=True, capture_output=True)


def setup_family(tmp):
    origin = tmp / "origin"
    origin.mkdir()
    (origin / "scrape.json").write_text('{"family": "fam", "setup": ["echo set-up >> setup.log"], "tasks": {"a": ["python", "a.py"]}}')
    git("init", "-q", "-b", "main", cwd=origin)
    git("add", ".", cwd=origin)
    git("commit", "-q", "-m", "one", cwd=origin)
    job = tmp / "job"
    git("clone", "-q", "--depth", "1", f"file://{origin}", str(job), cwd=tmp)
    return origin, job


def test_missing_task_fetches_once_and_runs_setup(tmp_path, monkeypatch):
    origin, job = setup_family(tmp_path)
    logs = []
    ctx = SimpleNamespace(family_dir=job)
    m = worker.load_manifest(job)
    monkeypatch.setattr(worker, "_last_refetch", [0.0])
    # nothing new upstream: same manifest, no setup
    assert worker.refetch_family(ctx, m, "b", logs.append) == m
    assert not (job / "setup.log").exists()
    # the family adds task b
    (origin / "scrape.json").write_text('{"family": "fam", "setup": ["echo set-up >> setup.log"], "tasks": {"a": ["python", "a.py"], "b": ["python", "b.py"]}}')
    git("commit", "-q", "-am", "two", cwd=origin)
    # within REFETCH_EVERY_S of the last fetch: no fetch
    assert "b" not in worker.refetch_family(ctx, m, "b", logs.append)["tasks"]
    monkeypatch.setattr(worker, "_last_refetch", [0.0])
    m2 = worker.refetch_family(ctx, m, "b", logs.append)
    assert "b" in m2["tasks"]
    assert (job / "setup.log").read_text().strip() == "set-up"
    assert any("moved" in x for x in logs)


def test_bad_manifest_after_fetch_keeps_old(tmp_path, monkeypatch):
    origin, job = setup_family(tmp_path)
    ctx = SimpleNamespace(family_dir=job)
    m = worker.load_manifest(job)
    (origin / "scrape.json").write_text('{"tasks": {"b": "not a list"}}')
    git("commit", "-q", "-am", "bad", cwd=origin)
    monkeypatch.setattr(worker, "_last_refetch", [0.0])
    assert worker.refetch_family(ctx, m, "b", lambda x: None) is m
    assert worker.load_manifest(job) == m


@pytest.mark.parametrize("step", ["exit 1", "sleep 20"])
def test_a_task_waits_until_its_setup_worked(tmp_path, monkeypatch, step):
    origin, job = setup_family(tmp_path)
    ctx, logs = SimpleNamespace(family_dir=job), []
    m = worker.load_manifest(job)
    monkeypatch.setattr(worker, "SETUP_TIMEOUT_S", 1)
    monkeypatch.setattr(worker, "REFETCH_EVERY_S", 0)
    ok = tmp_path / "ok"
    (origin / "scrape.json").write_text(json.dumps({"family": "fam", "setup": [f"test -e {ok} || {step}", "echo set-up >> setup.log"],
                                                    "tasks": {"a": ["python", "a.py"], "b": ["python", "b.py"]}}))
    git("commit", "-q", "-am", "two", cwd=origin)
    assert worker.refetch_family(ctx, m, "b", logs.append) is m            # no task b without its packages
    assert worker.load_manifest(job) == m and not (job / "setup.log").exists() and "setup step failed" in logs[-1]
    ok.touch()
    assert "b" in worker.refetch_family(ctx, m, "b", logs.append)["tasks"]      # tried again, and it worked
    assert (job / "setup.log").read_text() == "set-up\n"


def test_the_other_workers_of_the_job_take_the_checkout_one_of_them_moved(tmp_path, monkeypatch):
    origin, job = setup_family(tmp_path)
    ctx, m = SimpleNamespace(family_dir=job), worker.load_manifest(job)
    monkeypatch.setattr(worker, "REFETCH_EVERY_S", 0)
    (origin / "scrape.json").write_text('{"setup": ["sleep 1; echo set-up >> setup.log"], "tasks": {"b": ["python", "b.py"]}}')
    git("commit", "-q", "-am", "two", cwd=origin)
    with ThreadPoolExecutor(2) as ex:
        got = list(ex.map(lambda _: worker.refetch_family(ctx, m, "b", lambda x: None), range(2)))
    assert ["b" in g["tasks"] for g in got] == [True, True]
    assert (job / "setup.log").read_text() == "set-up\n"                       # one setup for the shared checkout


def test_no_git_checkout_is_left_alone(tmp_path, monkeypatch):
    (tmp_path / "scrape.json").write_text('{"tasks": {"a": ["python", "a.py"]}}')
    m = worker.load_manifest(tmp_path)
    monkeypatch.setattr(worker, "_last_refetch", [0.0])
    assert worker.refetch_family(SimpleNamespace(family_dir=tmp_path), m, "b", lambda x: None) is m
