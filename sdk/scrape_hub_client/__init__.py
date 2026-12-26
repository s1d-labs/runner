"""Client for scrape-hub, used by scrapers running in GitHub Actions (or anywhere with a token).

    from scrape_hub_client import HubClient
    hub = HubClient("my-project", job_index=3, total_jobs=20)
    for item in hub.claim(1):
        ... scrape ...
        hub.record(record_id, {...})
        hub.metric("captcha_ok")           # any counter name; the dashboard charts them
        hub.complete([item["key"]], "done", fetched=n)
    hub.close()

Speed is set from the dashboard and comes back on every call as `hub.settings`:
{"threads": 4, "delay_ms": 0, "paused": False, "throttled": False, ...}. A scraper should size its concurrency from
`hub.settings["threads"]`, sleep `delay_ms` between requests, and idle while `paused` (`hub.wait_while_paused(stop)`).

In a workflow, grant `permissions: id-token: write`; the client then mints a short-lived OIDC token for the
hub's audience, which is how the hub knows the real repository. Outside Actions, set SCRAPE_HUB_TOKEN (the hub's
legacy token) and SCRAPE_HUB_REPO.

Pool workers (runner/worker.py in s1d-labs/runner) ask the hub what to do next:

    from scrape_hub_client import PoolClient
    pool = PoolClient()
    work = pool.assign("myfamily", job_index=0, total_jobs=1, worker="runner-1/1234")
    if work is None:
        print(pool.reason)                 # "wait": try again later; "done" (or anything else): stop

Helpers for task scripts (0.10.0): `stop_flag()` (an Event set on SIGINT/SIGTERM), `timed_get(hub, session, url)` /
`timed_request` / `count_request` (the request metrics n_http, t_http_s, http_<code>, http_error), `LocalHub` (a stand-in for
HubClient in a task's --local mode) and `ca_bundle()` (certifi + public intermediate certificates that some sites do not send).
"""
import hashlib
import http.cookiejar
import math
import os
import random
import re
import secrets
import threading
import time
from collections import Counter, deque

import requests

__version__ = "0.18.0"
__all__ = ["HubClient", "PoolClient", "HubError", "HubRejected", "register_project", "seed_queue", "list_queue", "replace_queue", "set_pool", "set_probes",
           "LocalHub", "stop_flag", "timed_request", "timed_get", "timed_post", "count_request", "ca_bundle"]

HUB_URL = os.environ.get("SCRAPE_HUB_URL", "https://scrape.s1d.me").rstrip("/")
AUDIENCE = os.environ.get("SCRAPE_HUB_AUDIENCE", HUB_URL)


class HubError(RuntimeError):
    """The hub answered with an error. `status` is the HTTP code, for example 507 when the project's bucket is full; `reason` is the start
    of the hub's answer. The reason is not in the text of a HubError: job logs can be public, and a proxy's 502 page is only noise there."""

    def __init__(self, message, status=None, reason=""):
        super().__init__(message)
        self.status, self.reason = status, reason


class HubRejected(HubError):
    """The hub refused the call (401, 403, 404 or 422): retrying will not help."""


DEFAULT_SETTINGS = {"threads": 4, "delay_ms": 0, "paused": False, "auto_backoff": True, "throttled": False, "reason": ""}


def _heartbeat_s():
    """Seconds between heartbeats: 30, or SCRAPE_HEARTBEAT_S (1-60; scrape-check sets it). In a pool job the runner drops SCRAPE_* names
    from a project's env, so that env can't change it. The hub hands a run's claimed items to others after 5 minutes without a call, hence the upper limit."""
    try:
        return min(60.0, max(1.0, float(os.environ.get("SCRAPE_HEARTBEAT_S") or 30)))
    except ValueError:
        return 30.0


def _hub_wait_s():
    """300, or SCRAPE_HUB_WAIT_S (0-3600; scrape-check sets 0: its hub runs beside the task). A pool job drops SCRAPE_* names from a project's env."""
    try:
        return min(3600.0, max(0.0, float(os.environ.get("SCRAPE_HUB_WAIT_S") or 300)))
    except ValueError:
        return 300.0


class _Auth:
    def __init__(self, hub_url=None):
        self.settings = dict(DEFAULT_SETTINGS)
        self.queue = {}
        self.hub = (hub_url or HUB_URL).rstrip("/")
        self.s = requests.Session()
        self._tok, self._tok_exp = None, 0

    def token(self):
        if os.environ.get("SCRAPE_HUB_TOKEN"):
            return os.environ["SCRAPE_HUB_TOKEN"]
        if time.time() < self._tok_exp - 60:
            return self._tok
        url, bearer = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL"), os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
        if not url:
            raise RuntimeError("no OIDC available: add `permissions: id-token: write` or set SCRAPE_HUB_TOKEN")
        # GitHub's token service has brief 503s; retry for ~2 min, and keep using the old token while it is still valid
        for i in range(8):
            try:
                r = requests.get(url, params={"audience": getattr(self, "audience", None) or AUDIENCE}, headers={"Authorization": f"Bearer {bearer}"}, timeout=20)
                r.raise_for_status()
                self._tok, self._tok_exp = r.json()["value"], time.time() + 240  # GitHub tokens last ~5 min
                return self._tok
            except (requests.RequestException, ValueError, KeyError):
                if i == 7:
                    raise
                if self._tok and time.time() < self._tok_exp + 50:
                    return self._tok
                time.sleep(min(30, 2 ** i) * (0.5 + random.random()))

    # The calls of a run whose failure ends the task: while the hub is away (a deploy or restart takes 15 s and more) they are tried for this long.
    HUB_WAIT_S = _hub_wait_s()
    _patient = re.compile(r"^/api/v1/runs(/\d+/(claim|complete|batches|finish|upload-urls))?$")

    def call(self, method, path, body=None, retries=4):
        last, i, end = None, -1, time.monotonic() + self.HUB_WAIT_S
        while True:
            i, away = i + 1, False
            try:
                headers = {"Authorization": f"Bearer {self.token()}"}
                if os.environ.get("SCRAPE_HUB_TOKEN"):
                    headers["X-Scrape-Repo"] = os.environ.get("SCRAPE_HUB_REPO", os.environ.get("GITHUB_REPOSITORY", "unknown/unknown"))
                    headers["X-Scrape-Run-Id"] = os.environ.get("SCRAPE_RUN_ID") or os.environ.get("GITHUB_RUN_ID", "")
                r = self.s.request(method, self.hub + path, json=body, headers=headers, timeout=30)
                if r.status_code < 400:
                    out = r.json()
                    if isinstance(out, dict) and isinstance(out.get("settings"), dict):
                        self.settings = out["settings"]   # speed knobs set on the dashboard; read via hub.settings
                    return out
                if r.status_code in (401, 403, 404, 422):
                    raise HubRejected(f"hub rejected {path}: {r.status_code} {r.text[:200]}", r.status_code, r.text[:200])
                last = HubError(f"hub {path}: {r.status_code}", r.status_code, r.text[:200])
                if r.status_code in (400, 409, 413, 507):   # as final as the four above, but not a HubRejected: a full bucket (507)
                    raise last                              # must not look like one bad item to callers that catch HubRejected
                away = r.status_code in (502, 503, 504) or 520 <= r.status_code <= 530
                if away and '"detail"' in r.text[:200]:     # the hub itself says 503, for example "object storage is not configured"
                    away = False
            except requests.RequestException as e:
                if isinstance(e, requests.exceptions.InvalidJSONError) and not isinstance(e, requests.exceptions.JSONDecodeError):
                    raise                                   # our body can't be encoded (NaN); a garbled answer is still retried
                last, away = e, isinstance(e, (requests.ConnectionError, requests.Timeout))
            if i < retries - 1:
                time.sleep(2 ** i)
            elif away and method == "POST" and self._patient.match(path) and time.monotonic() < end:
                if i == retries - 1:
                    print(f"[hub] no answer from the hub ({type(last).__name__}); trying again for up to {self.HUB_WAIT_S // 60} minutes", flush=True)
                time.sleep(min(20, 2 ** min(i, 10)) * random.uniform(0.5, 1.5))     # not all runners at the same moment
            else:
                raise last


def register_project(name, title="", unit_label="item", record_label="record", expected_units=0, expected_records=0, hub_url=None):
    """Create or update a project. The calling repo becomes its owner on first use."""
    return _Auth(hub_url).call("PUT", f"/api/v1/projects/{name}", {
        "title": title, "unit_label": unit_label, "record_label": record_label,
        "expected_units": expected_units, "expected_records": expected_records})


def seed_queue(project, items, reset_failed=False, hub_url=None, chunk=500):
    """items: [{"key": str, "payload": {...}}]. Put the expected record count in payload["expected"] to get ETAs."""
    a, added, reset = _Auth(hub_url), 0, 0
    for i in range(0, max(len(items), 1), chunk):
        r = a.call("POST", f"/api/v1/projects/{project}/queue", {"items": items[i:i + chunk], "reset_failed": reset_failed})
        added, reset = added + r["added"], reset + r["reset"]
    return {"added": added, "reset": reset}


def set_pool(project, family, task, target="", env=None, probe=None, max_workers=None, pool=True, geo=None, proxy=None, threads=None,
             delay_ms=None, proxy_only=None, hub_url=None):
    """Put a project in the pool (or take it out with pool=False). Only the family's own repo, s1d-labs/<family>, may do this
    (from GitHub Actions). task: a task name from your scrape.json; target: the host the work hits (the hub caps workers per
    target); env: what your command needs; probe: the name of one of your health checks (work holds while it fails);
    geo: a two-letter country code ("IN") when the target only answers from that country: then only the hub's pool servers in
    that country get the work, never GitHub runners ("" clears it); proxy: a two-letter country code ("IN") to run the work on
    GitHub runners through one of the hub's proxies in that country, one proxy per worker; the task gets it as HTTPS_PROXY /
    HTTP_PROXY / SCRAPE_PROXY ("" clears it). geo and proxy together: both the India servers and proxied GitHub workers take it.
    threads (1-32) / delay_ms (0-5000): the speed each worker process gets in hub.settings; the hub's throttles may lower it while the
    site pushes back, and the family owner can change it on the dashboard (running Setup again sets it back to what's here).
    proxy_only: lend this project only these proxies: labels ("in-06") or IP prefixes ("91.124.42.") - for a site that refuses some of
    the hub's IP ranges; [] = any. Its health check then also goes through those proxies."""
    body = {"pool": pool, "family": family, "task": task, "target": target, "env": dict(env or {})}
    body.update({k: v for k, v in (("probe", probe), ("max_workers", max_workers), ("geo", geo), ("proxy", proxy), ("threads", threads),
                                   ("delay_ms", delay_ms), ("proxy_only", list(proxy_only) if proxy_only is not None else None)) if v is not None})
    return _Auth(hub_url).call("PUT", f"/api/v1/projects/{project}/pool", body)


def set_probes(family, targets, hub_url=None):
    """Replace the family's health checks: targets = [{"name": "myfamily:site", "url": "https://...", "expect": "text on the page"}].
    The hub checks each once a minute (up = HTTP 200 within 20 s and, if given, `expect` in the page). Family repo only.
    India-only sites: add "proxy": "IN" (the hub checks through one of its Indian proxies, a second one if the first fails); checks used
    by a project with proxy / geo "IN" go through a proxy anyway."""
    return _Auth(hub_url).call("PUT", f"/api/v1/families/{family}/probes", {"targets": list(targets)})


def list_queue(project, status="pending", hub_url=None, page=1000):
    """All queue items with this status, as [{"key", "partition_id", "status", "payload"}]. Owner only."""
    a, out, after = _Auth(hub_url), [], ""
    while True:
        r = a.call("GET", f"/api/v1/projects/{project}/queue?status={status}&limit={page}&after={requests.utils.quote(after)}")
        out += r["items"]
        if not r["next"]:
            return out
        after = r["next"]


def replace_queue(project, remove, add, hub_url=None):
    """Atomically swap pending items. Fails (nothing changes) if any key in `remove` is no longer pending."""
    return _Auth(hub_url).call("POST", f"/api/v1/projects/{project}/queue/replace", {"remove": list(remove), "add": list(add)})


def _wire_size(rec):
    """Bytes this record takes in a batch. ValueError, TypeError or RecursionError: the hub cannot store it (NaN, a datetime, half of a
    surrogate pair)."""
    js = requests.compat.json              # the encoder requests uses for the call itself
    text = js.dumps(rec, allow_nan=False)
    if "\\ud" in text:                     # maybe a surrogate; pairs are fine (loads joins them), a lone one fails here
        js.dumps(js.loads(text), ensure_ascii=False).encode()
    return len(text)


def _failure_id(kind, key):
    """kind and key in a form the hub takes (kind: a-z 0-9 _ -, at most 32 characters; key: 1-300). One it refuses would block every
    later batch of the run. A good kind or key is not changed."""
    kind = re.sub(r"[^a-z0-9_-]+", "-", str(kind).lower()).lstrip("_-")[:32]
    return {"kind": kind or "other", "key": _text(key)[:300] or "(empty key)"}


def _text(x):
    """x as text the hub can store: half of a surrogate pair cannot be sent, and a NUL cannot be in the database."""
    return str(x).encode("utf-8", "replace").decode().replace("\0", "")


def _storage_session():
    """The Session for uploads: apart from the one for the hub, so the hub's token never goes to storage. Threads share its open connections."""
    s = requests.Session()
    s.mount("https://", requests.adapters.HTTPAdapter(pool_maxsize=64))
    s.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=()))       # keep none: a cookie jar is not safe between threads
    return s


class HubClient(_Auth):
    # record() sends once this many records or bytes wait, and no call carries more (one larger record goes alone). A call costs almost
    # the same with 0 or 25 records, so small batches mostly wait for the round trip. A family can set HubClient.FLUSH_RECORDS = 25.
    FLUSH_RECORDS, FLUSH_BYTES = 250, 1_000_000
    # Records one run may leave out as unusable: at most this many, and never more than it has stored. One more raises, as then the
    # scraper is wrong, not a record.
    MAX_REJECTED = 25
    rejected = _stored = _pending_bytes = 0

    def __init__(self, project, job_index=0, total_jobs=1, hub_url=None, note=""):
        super().__init__(hub_url)
        self.project, self.job_index, self.total_jobs = project, job_index, total_jobs
        self.lock = threading.Lock()
        self.pending = []
        self.errors = self.blocked = 0
        self.metrics = Counter()
        self.failures, self.cleared = [], []
        self._storage = _storage_session()
        run = self.call("POST", "/api/v1/runs", {
            "project": project, "job_index": job_index, "total_jobs": total_jobs,
            "egress_ip": self._egress_ip(), "note": note})
        self.run_id = run["run_id"]
        if run.get("live"):
            print(f"[hub] warning: another client of this workflow run reports as slice {job_index} of {project} right now. Two clients with one job_index share "
                  "a run: when one closes it, the other's items go to somebody else. Give each its own job_index (not a restart? then check it).", flush=True)
        self._stop = threading.Event()
        self._beat_sending = threading.Lock()     # held while the heartbeat thread sends a batch; close() waits for it
        threading.Thread(target=self._heartbeat_loop, daemon=True).start()

    @staticmethod
    def _egress_ip():
        try:
            return requests.get("https://api.ipify.org", timeout=8).text.strip()
        except Exception:
            return ""

    # -- reporting ----------------------------------------------------------
    def record(self, record_id, data):
        rec = {"record_id": str(record_id), "data": data}
        try:
            size = _wire_size(rec)
        except (ValueError, TypeError, RecursionError):
            size = 0                       # flush() reports it
        with self.lock:
            self.pending.append(rec)
            self._pending_bytes += size
            full = len(self.pending) >= self.FLUSH_RECORDS or self._pending_bytes >= self.FLUSH_BYTES
        if full:
            self.flush()

    def error(self, n=1):
        with self.lock:
            self.errors += n

    def block(self, n=1):
        with self.lock:
            self.blocked += n

    def metric(self, name, value=1):
        """Count anything: hub.metric("captcha_fail"). Names are a-z 0-9 - _ ; `x_ok` / `x_fail` pairs show a success rate. A value that is
        not a finite number is left out: it cannot be sent, and it blocked every later batch of the run."""
        try:
            value = value if type(value) is int else float(value)
            if not math.isfinite(value):
                raise ValueError("not finite")
        except (TypeError, ValueError, OverflowError) as e:
            print(f"[hub] metric {_text(name)[:64]} left out: {_text(value)[:60]} is no number ({type(e).__name__})", flush=True)
            return
        with self.lock:
            self.metrics[name] += value

    def failure(self, kind, key, reason="", **detail):
        """Record something that could not be fetched, e.g. hub.failure("document", "2018_X_1/report.pdf", "site refused", org_name="..").
        One row per (kind, key); reporting it again updates the row and counts another attempt. kind: a-z 0-9 _ -, at most 32 characters
        (others are replaced); a detail that is not JSON (NaN, a datetime) is sent as text."""
        for k, v in detail.items():
            try:
                _wire_size(v)
            except (ValueError, TypeError, RecursionError):
                detail[k] = _text(v)
        with self.lock:
            self.failures.append({**_failure_id(kind, key), "reason": _text(reason)[:500], "detail": detail})

    def clear_failure(self, kind, key):
        """The thing that failed before has now succeeded: remove it from the failures list."""
        with self.lock:
            self.cleared.append(_failure_id(kind, key))

    def _reject(self, rec, why):
        """Report a record the hub can never store, instead of sending it again and again."""
        with self.lock:
            if self.rejected >= min(self.MAX_REJECTED, self._stored):
                raise RuntimeError(f"record {rec['record_id']!a} cannot be stored ({why!a}); this run stored {self._stored} records and left out {self.rejected}")
            self.rejected += 1
        rid, why = _text(rec["record_id"]), _text(why)
        print(f"[hub] record {rid[:200]} not stored: {why[:300]}", flush=True)
        self.failure("record", rid or "(empty id)", why)
        self.metric("record_rejected")

    def _parts(self, recs):
        """(parts, bad): recs in lists of at most FLUSH_RECORDS and about FLUSH_BYTES, in order, and [(record, reason)] for those that
        cannot be encoded."""
        parts, bad, size = [[]], [], 0
        for rec in recs:
            try:
                n = _wire_size(rec)
            except (ValueError, TypeError, RecursionError) as e:
                bad.append((rec, f"{type(e).__name__}: {e}"))
                continue
            if parts[-1] and (len(parts[-1]) >= self.FLUSH_RECORDS or size + n > self.FLUSH_BYTES):
                parts.append([])
                size = 0
            parts[-1].append(rec)
            size += n
        return parts, bad

    def flush(self, note=None):
        """Send what has been collected since the last call. True if there was something to send."""
        with self.lock:
            recs, err, blk, met = self.pending, self.errors, self.blocked, dict(self.metrics)
            fails, clr = self.failures[:500], self.cleared[:2000]
            self.failures, self.cleared = self.failures[500:], self.cleared[2000:]
            self.pending, self.errors, self.blocked, self.metrics = [], 0, 0, Counter()
            self._pending_bytes, rejected = 0, self.rejected
            more = bool(self.failures or self.cleared)
        if not (recs or err or blk or met or note or fails or clr):
            return False
        counts = {"errors": err, "blocked": blk, "note": note, "metrics": met, "failures": fails, "clear": clr}
        parts, bad = [recs], []            # what is not stored yet, and what never can be
        try:
            parts, bad = self._parts(recs)
            while parts:
                part, t0 = parts[0], time.time()
                try:
                    # sorted: two runs that write the same ids then lock them in the same order (a repeated id keeps its last value)
                    self.call("POST", f"/api/v1/runs/{self.run_id}/batches",
                              {"records": sorted(part, key=lambda r: str(r["record_id"])), **(counts or {}), "latency_ms": getattr(self, "_last_ms", 0),
                               "request_id": secrets.token_hex(8)})      # the same on every try of this call, so that the hub counts it once
                except HubRejected as e:
                    if e.status != 422 or not part:
                        raise
                    if counts:
                        parts.insert(0, [])                                  # the counters alone: if those are refused, no record is to blame
                    elif len(part) > 1:
                        parts[:1] = [part[:len(part) // 2], part[len(part) // 2:]]
                    else:
                        bad.append((parts.pop(0)[0], str(e)))
                    continue
                self._last_ms = int((time.time() - t0) * 1000)   # reported with the next batch
                parts.pop(0)
                counts = None                                    # they travel once, with the first call
                with self.lock:
                    self._stored += len(part)
            while bad:                                           # last, so that the good records are stored even if this raises
                self._reject(*bad[0])
                bad.pop(0)
        except Exception:
            with self.lock:  # keep the data for the next flush
                self.pending = [r for p in parts for r in p] + [r for r, _ in bad] + self.pending
                if counts:
                    self.errors += err
                    self.blocked += blk
                    self.metrics.update(met)
                    self.failures = fails + self.failures
                    self.cleared = clr + self.cleared
            raise
        if more or self.rejected > rejected:                     # failures left over, or just reported here: send them now, not after complete()
            self.flush()
        return True

    def _heartbeat_loop(self):
        every, beats = _heartbeat_s(), 0
        ip_beats = round(300 / every)
        while not self._stop.wait(every):
            beats += 1
            sent, retries = False, 4
            with self._beat_sending:
                if self._stop.is_set():      # closed meanwhile: close() sends what is left
                    return
                try:
                    sent = self.flush()
                except Exception as e:
                    print(f"[hub] sending a batch failed, will retry: {e}", flush=True)
                    retries = 1              # the batch was tried up to 4 times: when the hub is down, don't do that twice per beat
            # Re-check our own address every ~5 minutes so the hub notices if it changes mid-run.
            check_ip = beats % ip_beats == 0
            if self._stop.is_set() or (sent and not check_ip):      # to the hub, the batch just sent was also a heartbeat
                continue
            try:
                self.call("POST", f"/api/v1/runs/{self.run_id}/heartbeat", {"egress_ip": self._egress_ip()} if check_ip else {},
                          retries=retries)
            except Exception as e:
                print(f"[hub] heartbeat failed: {e}", flush=True)

    def wait_while_paused(self, stop=None, timeout=None, poll=1.0):
        """Sleep while the hub says paused. It reads hub.settings, which the heartbeat refreshes: no calls to the hub of its own.
        Ends early, still paused, when `stop` (an Event, e.g. from stop_flag()) is set, after `timeout` seconds, or when the client is
        closed. True if work may go on, False if the hub still says paused.

            while not stop.is_set():
                if not hub.wait_while_paused(stop):
                    break
                items = hub.claim(1, steal=True, retry_failed=True)"""
        end = None if timeout is None else time.monotonic() + timeout
        while self.settings.get("paused"):
            left = poll if end is None else min(poll, end - time.monotonic())
            if left <= 0 or self._stop.is_set() or (stop or self._stop).wait(left):
                return False
        return True

    # -- queue --------------------------------------------------------------
    def claim(self, limit=1, steal=False, retry_failed=False):
        """Next queue items for this runner's slice. steal=True also takes work from other slices once this one is empty.
        retry_failed=True also hands out windows that failed a few minutes ago once nothing is pending (never while the target
        is down). After the call, `hub.queue` is {"pending": n, "claimed": n, "retry": n} for the whole project, so a runner that
        gets nothing can tell "all done" from "others are working, or failed windows are waiting to be retried"."""
        # request_id: when the answer comes too late, the next try gets the same items (else they stay claimed and nobody works on them)
        out = self.call("POST", f"/api/v1/runs/{self.run_id}/claim", {"project": self.project, "limit": limit, "steal": steal, "retry_failed": retry_failed,
                                                                      "request_id": secrets.token_hex(8)})
        self.queue = out.get("queue", {})
        return out["items"]

    def complete(self, keys, status="done", error="", fetched=None):
        keys = list(keys)
        self.flush()
        out = self.call("POST", f"/api/v1/runs/{self.run_id}/complete",
                        {"keys": keys, "status": status, "error": error, "fetched": fetched})
        lost = (out or {}).get("not_held")
        if lost:
            print(f"[hub] {len(lost)} of {len(keys)} items were not changed, this run no longer holds them (another runner has them, or they are done): "
                  + ", ".join(_text(k)[:60] for k in lost[:5]), flush=True)

    def extra(self, name, body):
        """Call an endpoint of this run's family app through the hub (POST /api/v1/runs/<run>/<name>; see docs/family-apps.md in
        s1d-labs/scrape-hub). The methods below are such extras, kept here for scrapers that already use them."""
        return self.call("POST", f"/api/v1/runs/{self.run_id}/{name}", body)

    def known(self, ids, chunk=1000):
        """The subset of these record ids the hub already stores (with parsed fields), for skipping work already done."""
        out = []
        for i in range(0, len(ids), chunk):
            out += self.call("POST", f"/api/v1/runs/{self.run_id}/known-records", {"ids": list(ids[i:i + chunk])})["known"]
        return out

    def backfill_todo(self, target, org_id, year, field="sections", limit=3000):
        """Records of one organisation and year in project `target` that still lack details.<field>: [{"record_id", "pages_key"}]."""
        return self.call("POST", f"/api/v1/runs/{self.run_id}/backfill/todo", {"target": target, "org_id": str(org_id), "year": str(year), "field": field, "limit": limit})["records"]

    def read_urls(self, target, keys):
        """Short-lived download links {key: url} for saved objects of project `target` (this repository must own it)."""
        return self.call("POST", f"/api/v1/runs/{self.run_id}/read-urls", {"target": target, "keys": list(keys)})["urls"]

    def patch_records(self, target, patches, field="sections"):
        """Set details.<field> on existing records of `target`. patches: [(record_id, value_dict)]. Other fields are left alone."""
        for i in range(0, len(patches), 500):
            self.call("POST", f"/api/v1/runs/{self.run_id}/patch-records", {"target": target, "field": field,
                      "patches": [{"record_id": r, "value": v} for r, v in patches[i:i + 500]]})

    def window_stored(self, org_id, from_date, to_date):
        """A family app extra (docs/family-apps.md in s1d-labs/scrape-hub): how many records of this organisation and date range are stored."""
        return self.call("POST", f"/api/v1/runs/{self.run_id}/window-stored", {"org_id": str(org_id), "from_date": from_date, "to_date": to_date})["stored"]

    # Upload links: worker threads ask at almost the same moment, so requests arriving within LINK_WAIT seconds of each other are sent to
    # the hub as one call (up to LINK_MAX files). At thousands of records a minute this cuts the hub's request load several times over.
    # A thread that is the only one to ask does not wait: nobody can join it. The hub refuses a call with more than LINK_LIMIT files.
    LINK_WAIT, LINK_MAX, LINK_LIMIT = 0.2, 250, 300
    LINK_ALONE = 30                        # seconds without a second thread before a thread counts as the only one
    _link_thread, _link_shared = None, 0.0     # the thread that asked last, and when two different threads last asked in turn

    def _links(self, files):
        if not hasattr(self, "_link_q"):
            with self.lock:
                if not hasattr(self, "_link_q"):
                    import queue
                    self._link_q = queue.Queue()
                    threading.Thread(target=self._link_loop, daemon=True).start()
        me = threading.get_ident()
        with self.lock:
            if self._link_thread not in (None, me):
                self._link_shared = time.time()
            self._link_thread = me
        done, box = threading.Event(), {}
        self._link_q.put((files, done, box))
        done.wait()
        if "error" in box:
            raise box["error"]
        return box["links"]

    def _link_loop(self):
        import queue
        held = None                        # a request that did not fit in the last call
        while True:
            batch, held = [held or self._link_q.get()], None
            n = len(batch[0][0])
            alone = time.time() - self._link_shared > self.LINK_ALONE
            deadline = time.time() + (0 if alone else self.LINK_WAIT)
            while n < self.LINK_MAX:
                try:
                    more = self._link_q.get(timeout=max(0, deadline - time.time()))     # after the deadline: only what already waits
                except queue.Empty:
                    break
                if n + len(more[0]) > self.LINK_LIMIT:
                    held = more
                    break
                batch.append(more)
                n += len(more[0])
            try:
                links = self.call("POST", f"/api/v1/runs/{self.run_id}/upload-urls", {"files": [x for f, _, _ in batch for x in f]})["urls"]
                i = 0
                for f, done, box in batch:
                    box["links"] = links[i:i + len(f)]
                    i += len(f)
                    done.set()
            except Exception as e:
                for _, done, box in batch:
                    box["error"] = e
                    done.set()

    # Uploads: the calling thread sends its own files; in a call with several files, up to UPLOAD_HELPERS more threads help. The helpers
    # are counted per client, not per call. After a "slow down" from storage there are half as many; each 100 good uploads add one back.
    UPLOAD_HELPERS = 3
    UPLOAD_BIG = 8_000_000                 # a larger file goes alone, after the others of its call
    LINK_OLD = 600                         # seconds; a link works for 900
    _up_busy, _up_cut, _up_ok, _up_hold = 0, 0, 0, 0.0     # helpers now, helpers taken away, uploads since then, no new file before this time

    def upload_many(self, files, attempts=8):
        """Store files in the hub's object storage. files: [(path, bytes, content_type)]; path is relative to this project.

        One call to the hub gets a one-time upload link per file; the bytes then go straight to storage (the hub never sees them), a few
        files at a time and in no fixed order. Each upload is checked against the storage's checksum of what it received.
        Returns [{path, key, bytes, md5, sha256}] in the order of `files`.
        Raises if a file still fails after `attempts` tries; files not started by then are not sent.
        """
        asked = time.time()
        links = self._links([{"path": p, "content_type": ct} for p, _, ct in files])
        same = {}
        for i, (path, _, _) in enumerate(files):
            same.setdefault(path, []).append(i)        # a path given twice stays in one thread, in order: the last one wins

        def big(group):
            return max(len(files[i][1]) for i in group) > self.UPLOAD_BIG
        todo, out, errors, helpers = deque(sorted(same.values(), key=big)), [None] * len(files), [], []

        def take(helper):
            with self.lock:
                if errors or not todo or (helper and (big(todo[0]) or self._up_busy > self.UPLOAD_HELPERS - self._up_cut)):
                    return None
                return todo.popleft()

        def send(group):
            if len(same) > 1:
                time.sleep(max(0.0, self._up_hold - time.time()))
            if errors:                                 # another file failed during the wait
                return
            for i in group:
                out[i] = self._put(*files[i], links[i], asked, attempts)

        def help_out():
            try:
                while group := take(helper=True):
                    send(group)
            except Exception as e:
                errors.append(e)
            finally:
                with self.lock:
                    self._up_busy -= 1

        try:
            while group := take(helper=False):
                if big(group):
                    for t in helpers:
                        t.join()
                else:
                    with self.lock:
                        more = max(0, min(len(todo), self.UPLOAD_HELPERS - self._up_cut - self._up_busy))
                        self._up_busy += more
                    for _ in range(more):
                        t = threading.Thread(target=help_out, daemon=True)
                        try:
                            t.start()
                            helpers.append(t)
                        except RuntimeError:           # the system gives no more threads: go on with those we have
                            with self.lock:
                                self._up_busy -= 1
                send(group)
        except BaseException as e:
            errors.append(e)                           # the helpers start no new file
            if not isinstance(e, Exception):
                raise                                  # Ctrl-C or exit: do not wait for them
        for t in helpers:
            t.join()
        if errors:
            raise errors[0]
        return out

    def _put(self, path, data, ctype, link, asked, attempts):
        """Upload one file, with retries. `asked`: when its link was requested."""
        md5 = hashlib.md5(data).hexdigest()
        last = None
        for i in range(attempts):
            wait = min(60.0, 2 ** i) * random.uniform(0.5, 1.5)              # 1, 2, 4 ... 60 s with jitter: about 3 minutes in all
            try:
                r = self._storage.put(link["url"], data=data, headers=link["headers"], timeout=180)
                etag = r.headers.get("ETag", "").strip('"')
                if r.status_code in (200, 201) and (not etag or etag == md5):
                    break
                last = RuntimeError(f"upload of {path}: HTTP {r.status_code}, etag {etag or '-'} vs md5 {md5}")
                if r.status_code in (429, 500, 503):        # storage says slow down (B2: 503 SlowDown): wait it out, never give up quickly
                    self._slow_down(wait)
                elif r.status_code == 403 and time.time() - asked > self.LINK_OLD:      # the link ran out while the file waited
                    now = time.time()
                    link = self._links([{"path": path, "content_type": ctype}])[0]
                    asked, wait = now, 0
            except requests.RequestException as e:
                last = e
                if i == 0 and isinstance(e, requests.ConnectionError):
                    wait = 0                                # storage had closed the kept connection: open a new one at once
            if i < attempts - 1:
                time.sleep(wait)
        else:
            self.metric("upload_failed")
            raise last
        with self.lock:
            self.metrics["uploaded_files"] += 1
            self.metrics["uploaded_bytes"] += len(data)
            self._up_ok += 1
            if self._up_ok >= 100:
                self._up_cut, self._up_ok = max(0, self._up_cut - 1), 0
        return {"path": path, "key": link["key"], "bytes": len(data), "md5": md5, "sha256": hashlib.sha256(data).hexdigest()}

    def _slow_down(self, wait):
        """Storage is busy: calls with several files start no new file for `wait` seconds, then go on with half the helpers."""
        self.metric("upload_slowdown")
        with self.lock:
            now = time.time()
            if now >= self._up_hold:                        # answers that come during the wait are the same slowdown
                self._up_cut = self.UPLOAD_HELPERS - (self.UPLOAD_HELPERS - self._up_cut) // 2
            self._up_ok, self._up_hold = 0, max(self._up_hold, now + wait)

    def note(self, text):
        self.call("POST", f"/api/v1/runs/{self.run_id}/heartbeat", {"note": text[:200]})

    CLOSE_WAIT = 35     # seconds: a little more than one request's timeout

    def close(self, state="finished", note=""):
        self._stop.set()
        sending = getattr(self, "_beat_sending", None)
        if sending and sending.acquire(timeout=self.CLOSE_WAIT):    # a batch the heartbeat thread is sending has to land before "finish"
            sending.release()
        try:
            self.flush()
        finally:
            self.call("POST", f"/api/v1/runs/{self.run_id}/finish", {"state": state, "note": note})


class PoolClient(_Auth):
    """Asks the hub's pool which work this runner process should do next (POST /api/v1/pool/assign).

    The hub picks the project, task, target and env; the runner only runs the family's command for it. `audience` is the OIDC audience to mint
    tokens for: by default SCRAPE_HUB_AUDIENCE, else the hub URL given here (else SCRAPE_HUB_URL).
    """

    def __init__(self, hub_url=None, audience=None):
        super().__init__(hub_url)
        self.audience = audience or os.environ.get("SCRAPE_HUB_AUDIENCE") or (hub_url.rstrip("/") if hub_url else AUDIENCE)
        self.reason = ""
        self.last = {}

    def assign(self, family, job_index=0, total_jobs=1, worker="", retries=4, exit_code=None, error=""):
        """The next assignment as a dict ({"family", "project", "task", "target", "env", "args", "max_minutes"}), or None when the
        hub has nothing for this worker; then `self.reason` is the hub's reason ("wait" = ask again later, "done" = stop).
        Raises HubRejected when the hub refuses this caller, else the last error: after `retries` failed
        attempts, or at once when it is final (400, 409, 413, 507). exit_code, error: how the last assignment's task ended, so that
        the hub gives this worker another project for a while and shows the reason on the project's card."""
        body = {"family": family, "job_index": int(job_index), "total_jobs": int(total_jobs), "worker": str(worker)[:200]}
        if exit_code is not None:
            body.update(exit_code=int(exit_code), error=_text(error)[:300])
        out = self.call("POST", "/api/v1/pool/assign", body, retries=retries)
        self.last = out if isinstance(out, dict) else {}
        work = self.last.get("work")
        self.reason = "" if work else str(self.last.get("reason") or "")
        return work or None


from .helpers import LocalHub, count_request, stop_flag, timed_get, timed_post, timed_request  # noqa: E402
from .tls import ca_bundle  # noqa: E402
