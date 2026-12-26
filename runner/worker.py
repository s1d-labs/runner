"""Pool worker: ask the hub what to do next, run it, repeat.

    python -m runner.worker --family myfamily --family-dir family --job-index 0 --total-jobs 2 [--hub URL] [--max-hours 5.5]
    python -m runner.worker --family myfamily --family-dir ../myfamily --dry-run --hub-fake    # local test: no hub, no site

Each round the worker calls POST {hub}/api/v1/pool/assign with
    {"family": ..., "job_index": i, "total_jobs": n, "worker": "<runner name>/<pid>"}
and the GitHub Actions OIDC token (the sdk mints it). The hub answers either
    {"work": null, "reason": "wait" | "done" | ...}
or
    {"work": {"family": "...", "project": "...", "task": "crawl", "target": "example.gov.in", "env": {"X": "y"}, "args": [...],
              "max_minutes": 60}}
The hub never interprets task / target / env: the family wrote them into its projects' settings. The family's repo
(s1d-labs/<family>, checked out at --family-dir) says in scrape.json which command each task runs:
    {"family": "...", "setup": ["pip install -r requirements.txt"], "tasks": {"crawl": ["python", "crawl.py"]}}
The worker runs that command in the family's checkout with the assignment's env, the assignment's args appended, and
    SCRAPE_JOB_INDEX, SCRAPE_TOTAL_JOBS, SCRAPE_MAX_HOURS, SCRAPE_HUB_URL, SCRAPE_POOL_PROJECT, SCRAPE_POOL_TARGET
then asks again when it exits. On "wait" it sleeps 30-120 s (jittered); on "done" or any other reason it exits 0. It stops at
--max-hours. Nothing in here knows any family. Only the standard library and the sdk (scrape_hub_client) are used.

Server mode (a machine the hub owner runs, e.g. in India; token from the hub's /runners page in SCRAPE_HUB_TOKEN):

    python -m runner.worker --server --families-dir /var/lib/scrape-worker/families --job-index 0 --total-jobs 4

asks without a family; the hub answers with work from any family whose project has a "geo" matching the server's region. The
worker keeps a checkout of each family it gets work for (s1d-labs/<family> at main, fetched again after FETCH_EVERY_S) with
its own venv: the sdk from this checkout, then scrape.json's setup commands, re-run whenever the family's commit changes.
"""
import argparse
import fcntl
import json
import os
import random
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

try:
    from . import relay
except ImportError:          # run as a plain script
    import relay  # type: ignore

ROOT = Path(__file__).resolve().parent.parent

try:
    from scrape_hub_client import HubRejected, PoolClient
except ImportError:  # running from a checkout without `pip install ./sdk`
    sys.path.insert(0, str(ROOT / "sdk"))
    from scrape_hub_client import HubRejected, PoolClient

MIN_LEFT_MINUTES = 10        # do not take new work with less time than this before the deadline
GRACE_MINUTES = 10           # a child that overruns its own --max-hours by this much is stopped
LEFTOVER_S = 60              # a process that a finished task left behind can still write this long
GIT_TIMEOUT_S, SETUP_TIMEOUT_S = 600, 1800
WAIT_MIN, WAIT_MAX = 30, 120  # back-off when the hub says "wait"

STOP = threading.Event()
FETCH_EVERY_S = 300           # server mode: how often a family's checkout is brought up to date
ORG = "s1d-labs"


class Ctx:
    """What a family function gets besides the assignment: who this worker is, its deadline, and how to run a command."""

    def __init__(self, args, log):
        self.args = args
        self.hub = args.hub.rstrip("/")
        self.job_index, self.total_jobs = args.job_index, args.total_jobs
        self.deadline = time.time() + args.max_hours * 3600
        self.dry_run = args.dry_run
        self.log = log
        self.child = None
        self.pool = None            # set by the loops: used to report proxy traffic (relay.py)
        self.worker_name = ""       # the name this worker gives the hub in /api/v1/pool/assign
        self.why = ""               # the last task's last line, or why it could not run: for the hub, when it failed
        self.proxy_dead = False     # the last task was stopped because its proxy is down

    def minutes_left(self):
        return (self.deadline - time.time()) / 60

    def run(self, cmd, cwd, env_extra, minutes):
        """Run cmd in cwd with os.environ + env_extra, stream its output, stop it GRACE_MINUTES after `minutes`.
        Returns its exit code (0 in a dry run)."""
        def _show(k, v):
            ku = k.upper()
            if "PROXY" in ku and ku != "NO_PROXY":
                return "<proxy>"
            if any(s in ku for s in ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "_KEY", "APIKEY")):
                print(f"::add-mask::{v}", flush=True)   # keep a family's secret env out of the public Actions log
                return "<secret>"
            return shlex.quote(v)
        shown = " ".join(f"{k}={_show(k, v)}" for k, v in env_extra.items())
        rel = os.path.relpath(cwd)
        self.log(f"{'would run' if self.dry_run else 'run'}: (cd {rel} && {shown} {shlex.join(cmd)})  [limit {minutes:.0f} min]")
        if self.dry_run:
            return 0
        env = dict(os.environ)
        env.pop("SCRAPE_PROJECT", None)   # the project follows from the assignment, never from a stray variable
        env.update(env_extra)
        env["PYTHONUNBUFFERED"] = "1"
        t0 = time.time()
        try:
            p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 bufsize=1, errors="replace", start_new_session=True)
        except (OSError, ValueError) as e:       # no such command, a NUL in the env: this task fails, the worker goes on
            self.why = f"could not start {cmd[0]!r}: {type(e).__name__}"
            self.log(f"could not start {cmd[0]!r}: {type(e).__name__}: {e}")
            return 127
        self.child = p
        killer = threading.Timer((minutes + GRACE_MINUTES) * 60, lambda: self._stop_child(p, "ran past its time limit"))
        killer.daemon = True
        killer.start()

        def show():
            for line in p.stdout:
                if line.strip():
                    self.why = re.sub(r"//[^/@\s]+@", "//***@", line.strip())[:300]        # no password of a proxy
                print(f"{self.prefix()}  | {line.rstrip()}", flush=True)
        reader = threading.Thread(target=show, daemon=True)
        reader.start()
        try:
            rc = p.wait()
            reader.join(LEFTOVER_S)
            if reader.is_alive():                # a process it started (a browser) still runs and holds its output open
                self.log("the task has ended but left a process behind; stopping it")
                _signal_group(p, signal.SIGKILL)
                reader.join(5)                   # no longer: a process in a session of its own is not stopped
        finally:
            killer.cancel()
            self.child = None
        self.log(f"exit {rc} after {(time.time() - t0) / 60:.1f} min")
        return rc

    def _stop_child(self, p, why):
        if p.poll() is not None:
            return
        self.log(f"stopping the child ({why})")
        try:
            os.killpg(p.pid, signal.SIGINT)   # lets the scraper close its hub run as failed instead of vanishing
            try:
                p.wait(60)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGTERM)
                try:
                    p.wait(30)
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def prefix(self):
        return f"[worker {self.job_index}/{self.total_jobs}]"


# -- the family's commands ----------------------------------------------------------------------------------------------------

ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
ENV_RESERVED = ("PATH", "PYTHON", "LD_", "HOME", "ACTIONS_", "GITHUB_", "RUNNER_", "SCRAPE_")
TASK_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")


def family_env(work, ctx):
    """The family's env from the assignment, minus anything that could change how the runner itself works."""
    env = work.get("env") or {}
    if not isinstance(env, dict):
        return {}
    out = {}
    for k, v in env.items():
        if isinstance(k, str) and ENV_NAME.match(k) and not k.startswith(ENV_RESERVED) and isinstance(v, (str, int, float)):
            out[k] = str(v)
        else:
            ctx.log(f"ignoring env {k!r} from the hub")
    return out


def load_manifest(family_dir):
    m = json.loads((Path(family_dir) / "scrape.json").read_text())
    tasks = m.get("tasks") or {}
    if not isinstance(tasks, dict) or not all(TASK_NAME.match(k) and isinstance(v, list) and v and all(isinstance(x, str) for x in v)
                                              for k, v in tasks.items()):
        raise ValueError("scrape.json: tasks must map task names to commands (lists of strings)")
    return m


def run_task(work, ctx, manifest, family_dir=None, python=None):
    """Run the family's command for this assignment's task; returns its exit code (2 when the assignment can't be run)."""
    task = work.get("task") or work.get("stage") or ""
    ctx.why, ctx.proxy_dead = "", False
    cmd = (manifest.get("tasks") or {}).get(task)
    if not cmd:
        ctx.why = f"no command for task {task!r} in scrape.json"
        ctx.log(f"no command for task {task!r} in scrape.json (has {sorted(manifest.get('tasks') or {})}); skipping")
        return 2
    extra = work.get("args") or []
    if not isinstance(extra, list) or not all(isinstance(a, str) for a in extra):
        ctx.log(f"args must be a list of strings, got {extra!r}; skipping")
        return 2
    minutes = _minutes(work, ctx)
    env = family_env(work, ctx)
    job_index = work.get("job_index", ctx.job_index)     # optional per-assignment slice; defaults to this worker's
    total_jobs = work.get("total_jobs", ctx.total_jobs)
    env.update({"SCRAPE_JOB_INDEX": str(int(job_index)), "SCRAPE_TOTAL_JOBS": str(int(total_jobs)), "SCRAPE_MAX_HOURS": f"{minutes / 60:.3f}",
                "SCRAPE_HUB_URL": ctx.hub, "SCRAPE_POOL_PROJECT": str(work.get("project") or ""), "SCRAPE_POOL_TARGET": str(work.get("target") or "")})
    proxy = work.get("proxy")
    counter = None
    if isinstance(proxy, dict) and isinstance(proxy.get("url"), str) and not ctx.dry_run:
        try:
            counter, local_url = relay.start_for(proxy["url"])
            if counter:
                proxy = {**proxy, "url": local_url}
        except Exception as e:  # noqa: BLE001 - counting must never stop the work: the task gets the proxy itself
            ctx.log(f"proxy traffic counter not started ({type(e).__name__}: {e}); the task uses the proxy directly, uncounted")
            counter = None
    env.update(proxy_env(proxy, ctx))
    ctx.log(f"{task} for {work.get('project') or '?'} on {work.get('target') or '?'}, slice {job_index} of {total_jobs}"
            + (f", through proxy {proxy.get('label')} ({proxy.get('exit')})" + (" (traffic counted)" if counter else "") if isinstance(proxy, dict) else ""))
    argv = [(python or sys.executable) if cmd[0] == "python" else cmd[0], *cmd[1:], *extra]
    if not counter:
        return ctx.run(argv, family_dir or ctx.family_dir, env, minutes)
    stop = threading.Event()
    label = str(proxy.get("label") or "")
    reporter = threading.Thread(target=_report_loop, args=(ctx, counter, label, stop), daemon=True)
    reporter.start()
    if ctx.pool is not None and hasattr(ctx.pool, "call"):
        threading.Thread(target=_watch_proxy, args=(ctx, counter, label, stop), daemon=True).start()
    try:
        return ctx.run(argv, family_dir or ctx.family_dir, env, minutes)
    finally:
        stop.set()
        reporter.join(timeout=5)
        counter.stop()
        _report(ctx, counter, label)
        up, down, conns = counter.totals()
        ctx.log(f"proxy {label} traffic: {relay.human(down)} in, {relay.human(up)} out, {conns} connections")


_usage_warned = [False]


def _report(ctx, counter, label):
    """Send the traffic since the last report to the hub (POST /api/v1/proxy/usage). Never raises."""
    up, down, conns = counter.take()
    if not (up or down or conns) or ctx.pool is None or not hasattr(ctx.pool, "call"):
        return
    try:
        ctx.pool.call("POST", "/api/v1/proxy/usage", {"label": label, "worker": ctx.worker_name, "bytes_up": up, "bytes_down": down,
                                                      "conns": conns}, retries=2)
    except Exception as e:  # noqa: BLE001 - an older hub (404) or a network blip: the work goes on; say so once
        if not _usage_warned[0]:
            _usage_warned[0] = True
            ctx.log(f"proxy traffic not reported to the hub ({type(e).__name__}: {str(e)[:120]}); the work goes on")


def _report_loop(ctx, counter, label, stop):
    while not stop.wait(relay.REPORT_EVERY_S):
        _report(ctx, counter, label)


ASK_AGAIN_S = 60


def _watch_proxy(ctx, counter, label, stop):
    """A proxy that takes no connections fails every open item within seconds: ask the hub to check it, and when it is down for the hub too, stop
    the task. The worker then gets another proxy with its next assignment."""
    while not stop.is_set():
        if not counter.dead.wait(1):
            continue
        try:
            ok = ctx.pool.call("POST", "/api/v1/proxy/report", {"label": label, "worker": ctx.worker_name}, retries=1).get("ok", True)
        except Exception as e:  # noqa: BLE001 - an older hub (404), or no answer: the task goes on
            ctx.log(f"could not ask the hub about proxy {label} ({type(e).__name__})")
            ok = True
        if not ok and not stop.is_set():
            ctx.log(f"proxy {label} is down")
            ctx.proxy_dead = True
            if ctx.child is not None:
                ctx._stop_child(ctx.child, "its proxy is down")
            return
        counter.dead.clear()
        stop.wait(ASK_AGAIN_S)


def _signal_group(p, sig):
    """Send sig to p and to what it started (p has a session of its own). No error when they are gone."""
    try:
        os.killpg(p.pid, sig)
    except OSError:
        pass


def _call(argv, timeout, **kw):
    """Run a git or setup command with its output captured. One that can't start or takes too long is a failed command (its returncode
    says so, its stderr why), not an exception: that would end the worker."""
    try:
        with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True, **kw) as p:
            try:
                out, err = p.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                # with what it started: a pip that goes on would disturb the next try
                _signal_group(p, signal.SIGTERM)         # first: git then removes its lock files; a left one blocks every later fetch
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    pass
                _signal_group(p, signal.SIGKILL)
                return subprocess.CompletedProcess(argv, 124, "", f"stopped after {timeout} s")
            return subprocess.CompletedProcess(argv, p.returncode, out, err)
    except OSError as e:
        return subprocess.CompletedProcess(argv, 127, "", f"{type(e).__name__}: {e}")


REFETCH_EVERY_S = 300         # runner mode: at most one fetch of the family per this many seconds for a task scrape.json lacks
_last_refetch = [0.0]


def refetch_family(ctx, manifest, task, log):
    """Runner mode: the job checked the family out once, at its start. A task added to the family after that start is missing from
    its scrape.json: fetch the family's main again (at most once per REFETCH_EVERY_S), run scrape.json's setup commands when the
    commit changed, and return the new manifest (else the one we have; also when a setup command failed: then the checkout goes back
    and the next fetch tries again). Before this, such items were skipped by every job that started before the push, until those jobs
    ended (civic-officials audit / bundle, 2026-11-13/14)."""
    src = Path(ctx.family_dir)
    if not (src / ".git").is_dir() or time.time() - _last_refetch[0] < REFETCH_EVERY_S:
        return manifest
    _last_refetch[0] = time.time()
    with open(src / ".git" / "refetch.lock", "w") as lock:       # the job's other workers share this checkout and its packages
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _refetch(src, manifest, task, log)


def _refetch(src, manifest, task, log):
    old = _git(["rev-parse", "HEAD"], src).stdout.strip()
    r = _git(["fetch", "--depth", "1", "origin", "main"], src)
    if r.returncode:
        log(f"task {task!r} is not in scrape.json and the family could not be fetched again: {r.stderr.strip()[-200:]}")
        return manifest
    new = _git(["rev-parse", "FETCH_HEAD"], src).stdout.strip()
    if new != old:
        r = _git(["reset", "--hard", "-q", "FETCH_HEAD"], src)
        if r.returncode:
            log(f"could not move the family checkout to {new[:12]}: {r.stderr.strip()[-200:]}")
            return manifest
    try:
        m = load_manifest(src)
    except (OSError, ValueError) as e:
        log(f"scrape.json at {new[:12]} can't be read ({e}); going back to {old[:12]}")
        _git(["reset", "--hard", "-q", old], src)
        return manifest
    if new == old:                               # nothing new, or another worker of this job has moved the checkout already
        return m
    log(f"task {task!r} was not in scrape.json: family moved {old[:12]} -> {new[:12]}; running its setup again")
    env = dict(os.environ)
    env.pop("SCRAPE_HUB_TOKEN", None)                # setup commands never need the hub
    for cmd in m.get("setup") or []:
        if isinstance(cmd, str):
            r = _call(["bash", "-c", cmd], SETUP_TIMEOUT_S, cwd=src, env=env)
            if r.returncode:
                log(f"setup step failed after the fetch ({cmd[:120]}): {(r.stderr or r.stdout).strip()[-300:]}; going back to {old[:12]}")
                _git(["reset", "--hard", "-q", old], src)
                return manifest
    return m


# -- server mode: a checkout + venv per family ------------------------------------------------------------------------------

FAMILY_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")


def _git(args, cwd=None):
    return _call(["git", *args], GIT_TIMEOUT_S, cwd=cwd)


def ensure_family(family, families_dir, log):
    """Server mode: the family's checkout (up to date within FETCH_EVERY_S) and its venv, set up for its current commit.
    Returns (checkout dir, manifest, venv python), or None when it can't be made ready (the worker then waits and asks again)."""
    if not FAMILY_NAME.match(family or ""):
        log(f"bad family name {family!r} from the hub")
        return None
    base = Path(families_dir) / family
    base.mkdir(parents=True, exist_ok=True)
    src, venv = base / "src", base / "venv"
    with open(base / ".lock", "w") as lock:          # the server's other worker processes share these folders
        fcntl.flock(lock, fcntl.LOCK_EX)
        stamp = base / ".fetched"
        if not (src / ".git").exists():
            r = _git(["clone", "--depth", "1", f"{os.environ.get('SCRAPE_FAMILY_GIT', 'https://github.com/' + ORG)}/{family}", str(src)])
            if r.returncode:
                log(f"could not clone {ORG}/{family}: {r.stderr.strip()[-300:]}")
                shutil.rmtree(src, ignore_errors=True)        # git removes it itself, unless it was stopped
                return None
            stamp.write_text(str(time.time()))
        elif time.time() - float(stamp.read_text() or 0 if stamp.exists() else 0) > FETCH_EVERY_S:
            r = _git(["fetch", "--depth", "1", "origin", "main"], src)
            if r.returncode == 0:
                _git(["reset", "--hard", "-q", "FETCH_HEAD"], src)
            else:
                log(f"could not update {ORG}/{family} (using the checkout we have): {r.stderr.strip()[-200:]}")
            stamp.write_text(str(time.time()))
        head = _git(["rev-parse", "HEAD"], src).stdout.strip()
        try:
            manifest = load_manifest(src)
        except (OSError, ValueError) as e:
            log(f"{ORG}/{family} has no usable scrape.json: {e}")
            return None
        python = venv / "bin" / "python"
        want = f"{head} {_sdk_version()}"
        done = base / ".setup-done"
        if not python.exists() or not done.exists() or done.read_text().strip() != want:
            if not _setup(src, venv, manifest, log, family):
                return None
            done.write_text(want)
        return src, manifest, str(python)


def _sdk_version():
    try:
        m = re.search(r'^version = "([^"]+)"', (ROOT / "sdk" / "pyproject.toml").read_text(), re.M)
        return m.group(1) if m else "?"
    except OSError:
        return "?"


def _setup(src, venv, manifest, log, family):
    """A fresh venv for the family's commit: the sdk from this checkout, then the family's setup commands (scrape.json "setup")
    with the venv first on PATH. Playwright's --with-deps is dropped: it needs root, and the server has those libraries already."""
    log(f"setting up {family} at {src}")
    if venv.exists():
        subprocess.run(["rm", "-rf", str(venv)], check=False)
    sdk = Path(tempfile.mkdtemp(prefix="sdk-")) / "sdk"       # the runner checkout is read-only here; pip builds in the source folder
    shutil.copytree(ROOT / "sdk", sdk, ignore=shutil.ignore_patterns("*.egg-info", "__pycache__", "build", "tests"))
    for d in [sdk, *sdk.rglob("*")]:                           # copytree keeps the read-only modes
        d.chmod(0o755 if d.is_dir() else 0o644)
    steps = [[sys.executable, "-m", "venv", str(venv)], [str(venv / "bin" / "pip"), "install", "-q", str(sdk)]]
    env = dict(os.environ, VIRTUAL_ENV=str(venv), PATH=f"{venv / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}")
    env.pop("SCRAPE_HUB_TOKEN", None)                # setup commands never need the hub
    for cmd in manifest.get("setup") or []:
        if isinstance(cmd, str):
            steps.append(["bash", "-c", cmd.replace(" --with-deps", "")])
    try:
        for argv in steps:
            r = _call(argv, SETUP_TIMEOUT_S, cwd=src, env=env)
            if r.returncode:
                log(f"setup of {family} failed at {shlex.join(argv)[:200]}: {(r.stderr or r.stdout).strip()[-400:]}")
                return False
    finally:
        shutil.rmtree(sdk.parent, ignore_errors=True)
    log(f"{family} is set up")
    return True


def proxy_env(proxy, ctx):
    """The hub lent this assignment a proxy (project with proxy="IN"): hand it to the task through the standard variables, which
    requests / httpx / curl / pip use by themselves, plus SCRAPE_PROXY for code that sets a proxy explicitly (Playwright). Calls to
    the hub and to GitHub go direct. The URL holds a password, so GitHub is told to mask it in the log."""
    if not isinstance(proxy, dict) or not isinstance(proxy.get("url"), str) or "://" not in proxy["url"]:
        return {}
    url = proxy["url"]
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::add-mask::{url}", flush=True)
        creds = url.split("://", 1)[1].rsplit("@", 1)[0]
        if ":" in creds:
            print(f"::add-mask::{creds.split(':', 1)[1]}", flush=True)
    hub_host = re.sub(r"^https?://", "", ctx.hub).split("/")[0].split(":")[0]
    # Storage goes direct: B2/R2 are not geo-blocked, and uploads through the Mumbai proxy failed (ProxyError to
    # s3.us-east-005.backblazeb2.com, 2026-11-09) and slowed every proxy worker.
    no_proxy = ",".join([hub_host, "localhost", "127.0.0.1", ".actions.githubusercontent.com", "github.com", ".github.com",
                         ".backblazeb2.com", ".r2.cloudflarestorage.com", "archive.s1d.me"])
    return {"HTTPS_PROXY": url, "HTTP_PROXY": url, "https_proxy": url, "http_proxy": url, "SCRAPE_PROXY": url,
            "SCRAPE_PROXY_LABEL": str(proxy.get("label") or ""), "SCRAPE_PROXY_EXIT": str(proxy.get("exit") or ""),
            "NO_PROXY": no_proxy, "no_proxy": no_proxy}


def _minutes(work, ctx):
    """The assignment's time budget, cut to what is left before this worker's deadline (2 minutes kept for wrap-up)."""
    try:
        asked = float(work.get("max_minutes") or 60)
    except (TypeError, ValueError):
        asked = 60.0
    return max(1.0, min(asked, ctx.minutes_left() - 2))


# -- hub --------------------------------------------------------------------------------------------------------------------

class FakePool:
    """--hub-fake: hands out one made-up assignment, then says "done"."""

    def __init__(self, family, task, env):
        self.family, self.task, self.env, self.given, self.reason = family, task, env, False, ""

    def assign(self, family, job_index=0, total_jobs=1, worker="", **last):
        if self.given:
            self.reason = "done"
            return None
        self.given = True
        return {"family": family, "project": f"{family}-test", "task": self.task, "target": "example.org", "env": dict(self.env),
                "args": [], "max_minutes": 60}


def _sleep(seconds, ctx):
    STOP.wait(max(0.0, min(seconds, ctx.deadline - time.time())))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m runner.worker", description="scrape-hub pool worker")
    ap.add_argument("--family", default="", help="scraper family (its code is the repo s1d-labs/<family>); with --server: only this "
                    "family's work for the server's region (default: any family, most waiting work first)")
    ap.add_argument("--server", action="store_true", help="pool server mode: any family's work for this server's region (see above)")
    ap.add_argument("--families-dir", default="/var/lib/scrape-worker/families", help="server mode: where family checkouts live")
    ap.add_argument("--family-dir", default="family", help="checkout of the family's repo (holds scrape.json)")
    ap.add_argument("--job-index", type=int, default=0, help="this worker's slot, 0-based")
    ap.add_argument("--total-jobs", type=int, default=1, help="how many workers run in this pool run")
    ap.add_argument("--hub", default=os.environ.get("SCRAPE_HUB_URL", "https://scrape.s1d.me"))
    ap.add_argument("--max-hours", type=float, default=5.5, help="stop taking work after this long")
    ap.add_argument("--worker", default="", help="name sent to the hub (default <runner name>/<pid>)")
    ap.add_argument("--dry-run", action="store_true", help="print what would run instead of running it (stops after one assignment)")
    ap.add_argument("--hub-fake", action="store_true", help="do not call the hub: fake one assignment (use with --dry-run)")
    ap.add_argument("--fake-task", default="", help="task of the fake assignment (default: the first in scrape.json)")
    ap.add_argument("--fake-env", action="append", default=[], metavar="NAME=VALUE", help="env of the fake assignment")
    args = ap.parse_args(argv)

    def log(msg):
        print(f"{time.strftime('%H:%M:%S')} {ctx.prefix()} {msg}", flush=True)

    ctx = Ctx(args, log)
    ctx.family_dir = Path(args.family_dir).resolve()
    if args.server:
        return server_loop(args, ctx, log)
    if not args.family:
        log("--family is required (or --server)")
        return 2
    try:
        manifest = load_manifest(ctx.family_dir)
    except (OSError, ValueError) as e:
        log(f"can't read the family's scrape.json in {ctx.family_dir}: {e}")
        return 2
    if manifest.get("family") and manifest["family"] != args.family:
        log(f"{ctx.family_dir}/scrape.json is for family {manifest['family']!r}, not {args.family!r}")
        return 2
    if args.hub_fake and not args.dry_run:
        log("--hub-fake only makes sense with --dry-run (the fake assignment is not real work)")
        return 2
    worker = args.worker or f"{os.environ.get('RUNNER_NAME') or socket.gethostname()}/{os.getpid()}"

    def on_signal(signum, _frame):
        log(f"got signal {signum}: finishing")
        STOP.set()
        if ctx.child is not None:
            threading.Thread(target=ctx._stop_child, args=(ctx.child, "worker is stopping"), daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    fake_env = dict(e.split("=", 1) for e in args.fake_env if "=" in e)
    pool = FakePool(args.family, args.fake_task or next(iter(manifest["tasks"]), "run"), fake_env) if args.hub_fake else PoolClient(ctx.hub)
    ctx.pool, ctx.worker_name = (None if args.hub_fake else pool), worker
    log(f"family {args.family}, hub {'(fake)' if args.hub_fake else ctx.hub}, worker {worker}, until {args.max_hours} h")
    errors = failures = done = 0
    last = {}           # how the last task ended, for the hub: it gives this worker another project first, and shows the reason
    while not STOP.is_set():
        if ctx.minutes_left() < (0 if args.dry_run else MIN_LEFT_MINUTES):
            log(f"deadline reached after {done} assignments")
            return 0
        try:
            work = pool.assign(args.family, job_index=args.job_index, total_jobs=args.total_jobs, worker=worker, **last)
            errors, last = 0, {}
        except HubRejected as e:
            log(f"the hub refused this worker: {e}. Is this repository registered on the hub's Runners page?")
            return 3
        except Exception as e:  # network trouble or a hub 5xx after the sdk's own retries: keep trying until the deadline
            errors += 1
            wait = min(300, 15 * 2 ** min(errors, 5)) * random.uniform(0.5, 1.5)
            log(f"hub error ({type(e).__name__}: {str(e)[:200]}); retrying in {wait:.0f} s")
            _sleep(wait, ctx)
            continue
        if work is None:
            if pool.reason == "wait":
                wait = random.uniform(WAIT_MIN, WAIT_MAX)
                log(f"no work yet ({getattr(pool, 'last', {}).get('detail') or 'wait'}); asking again in {wait:.0f} s")
                _sleep(wait, ctx)
                continue
            log(f"no more work ({pool.reason or 'no reason given'}: {getattr(pool, 'last', {}).get('detail', '')}); {done} assignments done")
            return 0
        family = work.get("family") or args.family
        if family != args.family:
            log(f"the hub sent work for family {family!r}, but this worker runs {args.family!r}; skipping it")
            rc = 2
        else:
            task = work.get("task") or work.get("stage") or ""
            if task and task not in (manifest.get("tasks") or {}):
                manifest = refetch_family(ctx, manifest, task, log)
            rc = run_task(work, ctx, manifest)
        done += 1
        if ctx.proxy_dead:
            log("asking for work with another proxy")
            continue
        last = {"exit_code": rc, "error": ctx.why if rc else ""}
        if rc == 0:
            failures = 0
        elif not STOP.is_set():
            failures += 1
            wait = min(300, 30 * failures) * random.uniform(0.75, 1.25)
            log(f"assignment ended with exit {rc}; next one in {wait:.0f} s")
            _sleep(wait, ctx)
        if args.dry_run and not args.hub_fake:
            log("dry run: stopping after one assignment")
            return 0
    log("stopped")
    return 0


def server_loop(args, ctx, log):
    """--server: ask for any family's work, make that family ready, run it; never stops for "done" (the hub says "wait")."""
    if not os.environ.get("SCRAPE_HUB_TOKEN"):
        log("server mode needs SCRAPE_HUB_TOKEN (the server's token from the hub's /runners page)")
        return 2
    os.environ.setdefault("SCRAPE_RUN_ID", f"{socket.gethostname()}-{int(time.time())}")
    worker = args.worker or f"{socket.gethostname()}/{args.job_index}"

    def on_signal(signum, _frame):
        log(f"got signal {signum}: finishing")
        STOP.set()
        if ctx.child is not None:
            threading.Thread(target=ctx._stop_child, args=(ctx.child, "worker is stopping"), daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    pool = PoolClient(ctx.hub)
    ctx.pool, ctx.worker_name = pool, worker
    log(f"server mode, hub {ctx.hub}, worker {worker}, run {os.environ['SCRAPE_RUN_ID']}, until {args.max_hours} h")
    errors = failures = done = 0
    while not STOP.is_set():
        if ctx.minutes_left() < MIN_LEFT_MINUTES:
            log(f"deadline reached after {done} assignments")
            return 0
        try:
            work = pool.assign(args.family, job_index=args.job_index, total_jobs=args.total_jobs, worker=worker)   # "" = any family
            errors = 0
        except HubRejected as e:
            log(f"the hub refused this server: {e}. Is its token current (hub /runners → Pool servers)?")
            _sleep(300, ctx)                         # systemd would restart us at once; ask again in a while instead
            continue
        except Exception as e:  # noqa: BLE001
            errors += 1
            wait = min(300, 15 * 2 ** min(errors, 5)) * random.uniform(0.5, 1.5)
            log(f"hub error ({type(e).__name__}: {str(e)[:200]}); retrying in {wait:.0f} s")
            _sleep(wait, ctx)
            continue
        if work is None:
            wait = random.uniform(WAIT_MIN, WAIT_MAX)
            log(f"no work ({pool.reason or 'wait'}: {pool.last.get('detail', '')}); asking again in {wait:.0f} s")
            _sleep(wait, ctx)
            continue
        ready = ensure_family(work.get("family") or "", args.families_dir, log)
        rc = run_task(work, ctx, ready[1], ready[0], ready[2]) if ready else 2
        done += 1
        if rc == 0:
            failures = 0
        elif not STOP.is_set():
            failures += 1
            wait = min(300, 30 * failures) * random.uniform(0.75, 1.25)
            log(f"assignment ended with exit {rc}; next one in {wait:.0f} s")
            _sleep(wait, ctx)
    log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
