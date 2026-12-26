import datetime
import hashlib
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

import scrape_hub_client as shc  # noqa: E402


class FakeResp:
    def __init__(self, status=200, etag=""):
        self.status_code, self.headers = status, {"ETag": f'"{etag}"'} if etag else {}


def make_client(monkeypatch, urls):
    c = object.__new__(shc.HubClient)          # skip __init__: no hub, no heartbeat thread
    c.run_id, c.settings, c.queue = 1, dict(shc.DEFAULT_SETTINGS), {}
    c.metrics, c.lock = shc.Counter(), shc.threading.Lock()
    c.pending, c.errors, c.blocked, c.failures, c.cleared = [], 0, 0, [], []
    c._storage = shc._storage_session()
    c.call = lambda method, path, body=None, retries=4: {"urls": [{"path": u, "key": "proj/" + u, "url": "https://r2/" + u, "headers": {"Content-Type": "x"}} for u in urls]}
    monkeypatch.setattr(shc.time, "sleep", lambda s: None)
    return c


def test_upload_many_checks_the_storage_checksum_and_reports_hashes(monkeypatch):
    data = b"hello world"
    seen = []
    c = make_client(monkeypatch, ["a/b.bin"])
    monkeypatch.setattr(c._storage, "put", lambda url, data, headers, timeout: seen.append((url, headers)) or FakeResp(200, hashlib.md5(data).hexdigest()))
    (r,) = c.upload_many([("a/b.bin", data, "application/octet-stream")])
    assert r["key"] == "proj/a/b.bin" and r["bytes"] == 11 and r["md5"] == hashlib.md5(data).hexdigest() and r["sha256"] == hashlib.sha256(data).hexdigest()
    assert seen == [("https://r2/a/b.bin", {"Content-Type": "x"})] and c.metrics["uploaded_files"] == 1 and c.metrics["uploaded_bytes"] == 11


def test_a_corrupted_upload_is_retried_then_succeeds(monkeypatch):
    data, calls = b"payload", []
    def put(url, data, headers, timeout):
        calls.append(1)
        return FakeResp(200, "deadbeef") if len(calls) == 1 else FakeResp(200, hashlib.md5(data).hexdigest())
    c = make_client(monkeypatch, ["x.bin"])
    monkeypatch.setattr(c._storage, "put", put)
    assert c.upload_many([("x.bin", data, "a/b")])[0]["bytes"] == 7 and len(calls) == 2


def test_an_upload_that_keeps_failing_raises_and_counts_it(monkeypatch):
    c = make_client(monkeypatch, ["x.bin"])
    monkeypatch.setattr(c._storage, "put", lambda url, data, headers, timeout: FakeResp(403))
    with pytest.raises(RuntimeError):
        c.upload_many([("x.bin", b"d", "a/b")])
    assert c.metrics["upload_failed"] == 1


def test_failures_and_clears_travel_with_the_next_flush_and_survive_a_failed_send(monkeypatch):
    sent = []
    c = make_client(monkeypatch, [])
    def call(method, path, body=None, retries=4):
        sent.append(body)
        if len(sent) == 1:
            raise RuntimeError("hub down")
        return {}
    c.call = call
    c.failure("document", "t1/report.pdf", "site refused", org_name="DRDO")
    c.clear_failure("document", "t2/ok.pdf")
    with pytest.raises(RuntimeError):
        c.flush()
    c.flush()                                                                   # the retry carries the same items
    assert sent[1]["failures"] == [{"kind": "document", "key": "t1/report.pdf", "reason": "site refused", "detail": {"org_name": "DRDO"}}]
    assert sent[1]["clear"] == [{"kind": "document", "key": "t2/ok.pdf"}]


HUB_KIND = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")       # what the hub takes as the kind of a failure


@pytest.mark.parametrize("kind,key,detail,want", [
    ("not_found", "a/b", {"n": 1, "l": ["x"]}, ("not_found", "a/b", {"n": 1, "l": ["x"]})),          # a good one is not changed
    ("HTTP Error", "k", {}, ("http-error", "k", {})),
    ("", "", {}, ("other", "(empty key)", {})),
    (None, None, {}, ("none", "None", {})),
    ("_x" * 40, "k" * 400, {}, ("x_" * 16, "k" * 300, {})),
    ("page", "a\ud800", {"v": "\ud800"}, ("page", "a?", {"v": "?"})),
    ("page", "a\0b", {}, ("page", "ab", {})),
    ("page", "k", {"at": datetime.date(2026, 12, 1), "n": 2, "f": float("nan")}, ("page", "k", {"at": "2026-12-01", "n": 2, "f": "nan"})),
])
def test_a_failure_is_always_one_the_hub_takes(monkeypatch, kind, key, detail, want):
    c = make_client(monkeypatch, [])
    stored = hub_that_stores(c)
    c.record("a", {})
    c.failure(kind, key, "why \ud800" if "\ud800" in str(key) else "why", **detail)
    c.clear_failure(kind, key)
    c.complete(["item"])
    (f,) = stored[0]["failures"]
    assert (f["kind"], f["key"], f["detail"]) == want and HUB_KIND.fullmatch(f["kind"])
    assert stored[0]["clear"] == [{"kind": want[0], "key": want[1]}]          # finds the failure it was reported as
    json.dumps(stored[0], allow_nan=False, ensure_ascii=False).encode()


def test_upload_link_requests_from_many_threads_go_to_the_hub_together(monkeypatch):
    c = make_client(monkeypatch, [])
    calls = []

    def fake_call(method, path, body=None, retries=4):
        calls.append(len(body["files"]))
        shc.threading.Event().wait(0.05)                                # a hub that takes some time (time.sleep is switched off here)
        return {"urls": [{"path": f["path"], "key": "proj/" + f["path"], "url": "https://b2/" + f["path"], "headers": {}} for f in body["files"]]}
    c.call = fake_call
    monkeypatch.setattr(c._storage, "put", lambda url, data, headers, timeout: FakeResp(200, hashlib.md5(data).hexdigest()))
    out, start = {}, shc.threading.Event()

    def worker(i):
        start.wait()
        out[i] = c.upload_many([(f"pages/t{i}.json.gz", b"x" * i, "application/gzip"), (f"docs/t{i}/01_a.pdf", b"y", "application/pdf")])
    ts = [shc.threading.Thread(target=worker, args=(i,)) for i in range(12)]
    [t.start() for t in ts]
    start.set()
    [t.join() for t in ts]
    assert sum(calls) == 24 and len(calls) <= 3                         # 12 records' links in a handful of hub calls, not 12
    for i in range(12):                                                  # and each thread got exactly its own links back
        assert [u["key"] for u in out[i]] == [f"proj/pages/t{i}.json.gz", f"proj/docs/t{i}/01_a.pdf"]


def pool_client(monkeypatch, put, base="https://b2/"):
    """A client that gets a link for every path asked, and `put(name, data)` -> HTTP status (None: 200) as the storage."""
    c = make_client(monkeypatch, [])
    c.call = lambda method, path, body=None, retries=4: {"urls": [{"key": "proj/" + f["path"], "url": base + f["path"], "headers": {}} for f in body["files"]]}
    if put:
        monkeypatch.setattr(c._storage, "put", lambda url, data, headers, timeout: FakeResp(put(url[len(base):], data) or 200))
    return c


def some(n, size=1):
    return [(f"f{i}", bytes([i]) * size, "a/b") for i in range(n)]


def test_many_files_use_a_few_kept_connections_and_never_carry_the_hub_token(monkeypatch):
    conns, auth, cookies, second = set(), [], [], shc.threading.Event()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_PUT(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            conns.add(self.client_address)
            auth.append(self.headers.get("Authorization"))
            cookies.append(self.headers.get("Cookie"))
            second.wait(10) if self.path == "/f0" else second.set()          # the first file ends after the second: only in parallel
            self.send_response(200)
            self.send_header("ETag", hashlib.md5(data).hexdigest())
            self.send_header("Content-Length", "0")
            self.send_header("Set-Cookie", "a=b; Path=/")
            self.end_headers()

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    shc.threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("SCRAPE_HUB_TOKEN", "secret")
    c = pool_client(monkeypatch, None, f"http://127.0.0.1:{srv.server_port}/")
    try:
        out = c.upload_many(some(40))
        assert [u["key"] for u in out] == [f"proj/f{i}" for i in range(40)] and len(conns) <= 1 + c.UPLOAD_HELPERS
        before = len(conns)
        for f in some(3):                                                    # one file per call, each from a new thread
            t = shc.threading.Thread(target=c.upload_many, args=([f],))
            t.start()
            t.join()
    finally:
        srv.shutdown()
        srv.server_close()
    assert len(conns) == before and auth == cookies == [None] * 43 and c.metrics["uploaded_files"] == 43


def test_one_bad_file_stops_the_rest_and_raises(monkeypatch):
    sent = []
    c = pool_client(monkeypatch, lambda name, data: sent.append(name) or shc.threading.Event().wait(0.002) or (403 if name == "f5" else 200))
    with pytest.raises(RuntimeError, match="upload of f5: HTTP 403"):
        c.upload_many(some(200))
    assert c.metrics["upload_failed"] == 1 and len(set(sent)) < 200 and c._up_busy == 0
    assert c.metrics["uploaded_files"] == len(set(sent)) - 1                 # what was started was finished


def test_a_503_makes_the_whole_pool_wait_and_shrink_and_good_uploads_grow_it_again(monkeypatch):
    busy, waits = {"f2", "f3"}, []

    def put(name, data):
        if name in busy:
            busy.remove(name)
            return 503
        while name in ("f0", "f1") and not c._up_hold:                       # under way when the 503 comes
            shc.threading.Event().wait(0.001)
    c = pool_client(monkeypatch, put)
    monkeypatch.setattr(shc.time, "sleep", waits.append)
    c.upload_many(some(8))
    assert c.metrics["upload_slowdown"] == 2 and c.metrics["uploaded_files"] == 8
    assert c._up_cut == 2                                                    # two answers in one wait cut the helpers once: 3 -> 1
    assert len([w for w in waits if w > 0]) > 2                              # not only the two files that got the answer
    for _ in range(2):
        c.upload_many(some(100))
    assert c._up_cut == 0


def test_the_last_of_two_files_with_the_same_path_wins(monkeypatch):
    stored, last = {}, shc.threading.Event()

    def put(name, data):
        if data == b"old":
            last.wait(0.3)                                                   # time for another thread to get ahead
        elif data == b"new":
            last.set()
        stored[name] = data
    c = pool_client(monkeypatch, put)
    out = c.upload_many([("latest.json", b"old", "a/b"), ("a", b"a", "a/b"), ("latest.json", b"new", "a/b"), ("b", b"b", "a/b")])
    assert stored["latest.json"] == b"new" and [u["bytes"] for u in out] == [3, 1, 3, 1]


def test_callers_share_the_helpers_and_a_big_file_goes_alone(monkeypatch):
    lock, now, peak, beside = shc.threading.Lock(), [], [], []

    def put(name, data):
        with lock:
            now.append(name)
            peak.append(len(now))
            if len(data) > 10:
                beside.append(list(now))
        shc.threading.Event().wait(0.1 if name == "f1" else 0.005)          # f1 goes to a helper
        with lock:
            now.remove(name)
    c = pool_client(monkeypatch, put)
    ts = [shc.threading.Thread(target=c.upload_many, args=(some(20),)) for _ in range(5)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert 5 < max(peak) <= 5 + c.UPLOAD_HELPERS and c._up_busy == 0
    c.UPLOAD_BIG = 10
    c.upload_many([("big", b"x" * 11, "a/b")] + some(12))
    assert beside == [["big"]]


def test_an_old_link_is_replaced_and_a_dropped_connection_is_retried_at_once(monkeypatch):
    asked, seen, waits = [], [], []
    c = make_client(monkeypatch, [])
    c.call = lambda method, path, body=None, retries=4: asked.append(1) or {"urls": [{"key": "k", "url": f"https://b2/link{len(asked)}", "headers": {}}]}

    def put(url, data, headers, timeout):
        seen.append(url[-5:])
        if len(seen) == 1:
            raise shc.requests.ConnectionError("reset by peer")
        return FakeResp(403 if url.endswith("link1") else 200)
    monkeypatch.setattr(c._storage, "put", put)
    monkeypatch.setattr(shc.time, "sleep", waits.append)
    monkeypatch.setattr(c, "LINK_OLD", -1)
    c.upload_many(some(1))
    assert seen == ["link1", "link1", "link2"] and not any(waits)


def test_a_big_file_is_not_sent_after_another_file_failed(monkeypatch):
    sent = []

    def put(name, data):
        sent.append(name)
        shc.threading.Event().wait(0.1 if name == "f1" else 0)              # f1 goes to a helper and fails while the caller waits for it
        return 403 if name == "f1" else 200
    c = pool_client(monkeypatch, put)
    c.UPLOAD_BIG = 10
    with pytest.raises(RuntimeError, match="upload of f1"):
        c.upload_many(some(2) + [("big", b"x" * 11, "a/b")])
    assert "big" not in sent


def test_uploads_go_on_when_the_system_gives_no_more_threads(monkeypatch):
    c = pool_client(monkeypatch, lambda name, data: 200)
    c._links([])                                                             # the thread that asks for links runs already

    def start(self):
        raise RuntimeError("can't start new thread")
    monkeypatch.setattr(shc.threading.Thread, "start", start)
    assert len(c.upload_many(some(5))) == 5 and c._up_busy == 0


@pytest.fixture
def hub(monkeypatch):
    """(client, answers, sleeps) with a small HTTP server: each request takes the next of `answers`, a (status, body), or None = the
    connection drops. The last answer repeats. `client.seen` counts requests."""
    answers, sleeps, seen = [], [], []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append(self.path)
            a = answers.pop(0) if len(answers) > 1 else answers[0]
            if a is None:
                self.close_connection = True
                return
            self.send_response(a[0])
            self.send_header("Content-Length", str(len(a[1])))
            self.end_headers()
            self.wfile.write(a[1])

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    shc.threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("SCRAPE_HUB_TOKEN", "x")
    monkeypatch.setattr(shc.time, "sleep", sleeps.append)
    c = shc._Auth(f"http://127.0.0.1:{srv.server_port}")
    c.seen = seen
    yield c, answers, sleeps
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("status", [400, 409, 413, 507])
def test_a_final_refusal_is_not_retried_and_has_a_status(hub, status):
    c, answers, sleeps = hub
    answers.append((status, b'{"detail":"bucket x is full"}'))
    with pytest.raises(RuntimeError, match=f"^hub /api/x: {status}$") as e:
        c.call("POST", "/api/x", {})
    assert e.value.reason == '{"detail":"bucket x is full"}'                # for the caller, not in the text: job logs can be public
    assert type(e.value) is shc.HubError and e.value.status == status       # not HubRejected: families fail one item on that and go on
    assert len(c.seen) == 1 and sleeps == []


def test_a_rejected_call_is_still_a_hubrejected(hub):
    c, answers, sleeps = hub
    answers.append((422, b"bad id"))
    with pytest.raises(shc.HubRejected, match="^hub rejected /api/x: 422 bad id") as e:
        c.call("POST", "/api/x", {})
    assert isinstance(e.value, shc.HubError) and e.value.status == 422 and e.value.reason == "bad id" and len(c.seen) == 1 and sleeps == []


@pytest.mark.parametrize("answer, error, status", [((429, b"slow down"), shc.HubError, 429), ((503, b"busy"), shc.HubError, 503),
                                                   (None, shc.requests.ConnectionError, None),
                                                   ((200, b"<html>"), shc.requests.exceptions.JSONDecodeError, None)])
def test_trouble_that_can_pass_is_retried_without_a_wait_after_the_last_try(hub, answer, error, status):
    c, answers, sleeps = hub
    answers.append(answer)
    with pytest.raises(error) as e:
        c.call("POST", "/api/x", {})
    assert not isinstance(e.value, shc.HubRejected) and getattr(e.value, "status", None) == status
    assert len(c.seen) == 4 and sleeps == [1, 2, 4]
    with pytest.raises(error):
        c.call("POST", "/api/x", {}, retries=2)
    assert len(c.seen) == 6 and sleeps == [1, 2, 4, 1]
    answers[:] = [answer, (200, b'{"ok": 1}')]
    assert c.call("POST", "/api/x", {}) == {"ok": 1}


def test_a_body_that_cannot_be_encoded_is_not_retried(hub):
    c, answers, sleeps = hub
    answers.append((200, b"{}"))
    with pytest.raises(shc.requests.exceptions.InvalidJSONError):
        c.call("POST", "/api/x", {"v": float("nan")})
    assert c.seen == [] and sleeps == []


# -- flush(): parts, failed sends, bad records -----------------------------------------------------------------------------------------
def hub_that_stores(c, refuse=lambda body, n: None):
    """Give client c a hub that keeps the batches it accepts. refuse(body, n) may return an exception for the n-th call."""
    stored = []
    n = shc.Counter()

    def call(method, path, body=None, retries=4):
        n["calls"] += 1
        e = refuse(body, n["calls"])
        if e:
            raise e
        stored.append(body)
        return {}
    c.call = call
    return stored


def ids(stored):
    return [r["record_id"] for b in stored for r in b["records"]]


def test_record_sends_at_250_records_or_1_mb_and_a_family_can_change_it(monkeypatch):
    c = make_client(monkeypatch, [])
    stored = hub_that_stores(c)
    for i in range(251):
        c.record(i, {})
    assert [len(b["records"]) for b in stored] == [250] and len(c.pending) == 1
    for i in range(3):
        c.record(f"big{i}", {"t": "x" * 400_000})
    assert len(stored) == 3 and c.pending == []                                  # 1.2 MB waited: sent as two calls
    c.FLUSH_RECORDS = 25
    for i in range(25):
        c.record(i, {})
    assert len(stored[-1]["records"]) == 25


def test_flush_splits_what_a_caller_put_in_pending_itself(monkeypatch):
    c = make_client(monkeypatch, [])
    stored = hub_that_stores(c)
    c.pending.extend({"record_id": f"{i:04d}", "data": {}} for i in range(600))
    c.pending.append({"record_id": "9999", "data": "x" * 1_500_000})             # over the limit by itself: goes alone
    c.flush()
    assert [len(b["records"]) for b in stored] == [250, 250, 100, 1] and len(set(ids(stored))) == 601


def test_when_a_later_call_fails_only_its_records_wait_and_the_counters_are_not_sent_again(monkeypatch):
    c = make_client(monkeypatch, [])
    stored = hub_that_stores(c, lambda body, n: RuntimeError("hub down") if n == 2 else None)
    c.pending.extend({"record_id": f"{i:04d}", "data": {}} for i in range(600))
    c.error(3), c.block(2), c.metric("n_http", 7), c.failure("page", "p", "gone"), c.clear_failure("page", "q")
    with pytest.raises(RuntimeError):
        c.complete(["item"])
    assert len(stored) == 1 and len(c.pending) == 350                            # and complete() did not mark the item done
    c.pending.append({"record_id": "new", "data": {}})
    c.complete(["item"])
    assert stored.pop() == {"keys": ["item"], "status": "done", "error": "", "fetched": None}
    assert ids(stored) == [f"{i:04d}" for i in range(600)] + ["new"]
    assert [sum(b.get(k, 0) for b in stored) for k in ("errors", "blocked")] == [3, 2]
    assert [b["metrics"] for b in stored if b.get("metrics")] == [{"n_http": 7}]
    assert [len(b.get(k, [])) for b in stored for k in ("failures", "clear")] == [1, 1, 0, 0, 0, 0]


def test_records_go_in_id_order_and_a_repeated_id_keeps_its_last_value_last(monkeypatch):
    c = make_client(monkeypatch, [])
    stored = hub_that_stores(c)
    for rid, v in (("b", 1), ("a", 1), ("b", 2), ("a", 2)):
        c.record(rid, v)
    c.flush()
    assert [(r["record_id"], r["data"]) for r in stored[0]["records"]] == [("a", 1), ("a", 2), ("b", 1), ("b", 2)]


@pytest.mark.parametrize("bad", [float("nan"), shc.threading, "broken \ud800 text"])
def test_a_record_that_cannot_be_encoded_is_reported_and_the_others_are_stored(monkeypatch, bad):
    c = make_client(monkeypatch, [])
    stored = hub_that_stores(c)
    for i in range(250):
        c.record(i, {"v": bad if i == 77 else "fine \U0001f600 😀"})     # a pair written as two halves is good text
    assert len(ids(stored)) == 249 and "77" not in ids(stored) and c.pending == []
    (f,) = [f for b in stored for f in b["failures"]]
    assert (f["kind"], f["key"]) == ("record", "77") and f["reason"]
    assert sum(b["metrics"].get("record_rejected", 0) for b in stored) == 1


def test_a_record_the_hub_refuses_is_found_by_halves_and_the_counters_go_once(monkeypatch):
    c = make_client(monkeypatch, [])
    calls = []
    refused = shc.HubRejected("hub rejected: 422", 422)
    stored = hub_that_stores(c, lambda body, n: calls.append(n) or (refused if any(r["record_id"] == "77" for r in body["records"]) else None))
    c.error(3)
    for i in range(250):
        c.record(i, {})
    assert sorted(ids(stored), key=int) == [str(i) for i in range(250) if i != 77] and len(calls) < 25
    assert sum(b.get("errors", 0) for b in stored) == 3
    assert [f["key"] for b in stored for f in b.get("failures", [])] == ["77"]


def test_a_422_for_the_counters_or_another_refusal_never_drops_a_record(monkeypatch):
    for status, bad_counter in ((422, True), (403, False), (404, False)):
        c = make_client(monkeypatch, [])
        stored = hub_that_stores(c, lambda body, n: shc.HubRejected("no", status) if not bad_counter or body.get("errors") else None)
        c.error()
        c.record("a", {}), c.record("b", {})
        with pytest.raises(shc.HubRejected):
            c.flush()
        assert [r["record_id"] for r in c.pending] == ["a", "b"] and c.errors == 1 and not stored and not c.failures


def test_a_scraper_whose_every_record_is_bad_still_stops(monkeypatch):
    c = make_client(monkeypatch, [])
    stored = hub_that_stores(c)
    c.record("a", {"v": float("nan")})
    for _ in range(2):                                                           # nothing stored in this run: no item may be marked done
        with pytest.raises(RuntimeError, match="stored 0 records and left out 0"):
            c.complete(["item"])
    assert not any("keys" in b for b in stored) and [r["record_id"] for r in c.pending] == ["a"]


@pytest.mark.parametrize("by_hub", [False, True])
def test_the_26th_bad_record_of_a_run_stops_it_and_the_good_ones_and_the_reports_are_sent(monkeypatch, by_hub):
    c = make_client(monkeypatch, [])
    refused = shc.HubRejected("hub rejected: 422", 422)
    stored = hub_that_stores(c, lambda body, n: refused if by_hub and any(r["data"] == "bad" for r in body.get("records", [])) else None)
    c.error(3)
    with pytest.raises(RuntimeError, match="stored 220 records and left out 25"):
        for i in range(250):
            c.record(i, ("bad" if by_hub else float("nan")) if i < 30 else i)
    assert sorted(ids(stored), key=int) == [str(i) for i in range(30, 250)] and len(c.pending) == 5
    with pytest.raises(RuntimeError):
        c.flush()                                                                # as close() does: still stops, but the reports go out
    assert sum(len(b.get("failures", [])) for b in stored) == 25 and sum(b.get("errors", 0) for b in stored) == 3


def test_an_answer_that_is_not_json_is_tried_again(monkeypatch):
    monkeypatch.setenv("SCRAPE_HUB_TOKEN", "x")
    monkeypatch.setattr(shc.time, "sleep", lambda s: None)
    page, good = shc.requests.Response(), shc.requests.Response()
    page.status_code = good.status_code = 200
    page._content, good._content = b"<html>busy</html>", b'{"ok": true}'
    a, answers = shc._Auth("http://127.0.0.1:9"), [page, good]
    monkeypatch.setattr(a.s, "request", lambda *x, **k: answers.pop(0))
    assert a.call("POST", "/x", {}) == {"ok": True} and not answers


def test_flush_sends_all_failures_that_wait(monkeypatch):
    c = make_client(monkeypatch, [])
    stored = hub_that_stores(c)
    for i in range(1200):
        c.failure("page", i, "gone")
    c.flush()
    assert [len(b["failures"]) for b in stored] == [500, 500, 200]


# -- heartbeat, pause, close ----------------------------------------------------------------------------------------------------------
class Beats:
    """Stands in for client._stop: lets the heartbeat loop run n times without waiting."""
    def __init__(self, n):
        self.n, self.waits = n, []

    def wait(self, s):
        self.waits.append(s)
        return len(self.waits) > self.n

    def is_set(self):
        return False


def test_a_batch_replaces_the_heartbeat_and_a_failed_batch_does_not(monkeypatch):
    c, sent, before = make_client(monkeypatch, []), [], {1: "ok", 2: "fail", 10: "ok"}
    c._egress_ip = lambda: "192.0.2.1"
    c._stop, c._beat_sending, tries = Beats(11), shc.threading.Lock(), {}

    def flush():
        what = before.get(len(c._stop.waits))
        if what == "fail":
            raise RuntimeError("hub down")
        return what == "ok"
    c.flush = flush

    def call(method, path, body=None, retries=4):
        sent.append((len(c._stop.waits), path.rsplit("/", 1)[1], body))
        tries[len(c._stop.waits)] = retries
    c.call = call
    c._heartbeat_loop()
    assert set(c._stop.waits) == {30}
    assert [n for n, _, _ in sent] == [2, 3, 4, 5, 6, 7, 8, 9, 10, 11]            # not 1; 2 although its batch failed
    assert [n for n, _, body in sent if body == {"egress_ip": "192.0.2.1"}] == [10]   # with the address, batch or not
    assert [n for n, r in tries.items() if r != 4] == [2] and tries[2] == 1           # one try after a batch that failed 4 times


@pytest.mark.parametrize("value,seconds", [(None, 30), ("", 30), ("1", 1), ("0", 1), ("-5", 1), ("3600", 60), ("soon", 30)])
def test_heartbeat_interval_from_the_environment_is_kept_in_bounds(monkeypatch, value, seconds):
    monkeypatch.delenv("SCRAPE_HEARTBEAT_S", raising=False)
    if value is not None:
        monkeypatch.setenv("SCRAPE_HEARTBEAT_S", value)
    assert shc._heartbeat_s() == seconds


def beating_client(monkeypatch, call):
    c = make_client(monkeypatch, [])
    monkeypatch.setattr(shc, "_heartbeat_s", lambda: 0.01)
    c.call, c._stop, c._beat_sending = call, shc.threading.Event(), shc.threading.Lock()
    return c, shc.threading.Thread(target=c._heartbeat_loop, daemon=True)


def test_close_waits_for_a_batch_the_heartbeat_is_still_sending(monkeypatch):
    landed, sending = [], shc.threading.Event()

    def call(method, path, body=None, retries=4):
        if path.endswith("/batches"):
            sending.set()
            shc.threading.Event().wait(0.3)                      # a slow hub
        landed.append(path.rsplit("/", 1)[1])
        return {}
    c, beat = beating_client(monkeypatch, call)
    c.record("r1", {})
    beat.start()
    assert sending.wait(5)
    c.close()
    assert landed == ["batches", "finish"]
    beat.join(5)
    assert not beat.is_alive() and landed == ["batches", "finish"]      # nothing after "finish": a late batch would reopen the run


def test_close_does_not_wait_for_a_stuck_heartbeat_call(monkeypatch):
    landed, stuck, free = [], shc.threading.Event(), shc.threading.Event()

    def call(method, path, body=None, retries=4):
        if path.endswith("/heartbeat"):
            stuck.set()
            free.wait(20)
        landed.append(path.rsplit("/", 1)[1])
        return {}
    c, beat = beating_client(monkeypatch, call)
    beat.start()
    assert stuck.wait(5)
    c.record("r1", {})
    t = shc.time.monotonic()
    c.close()
    assert shc.time.monotonic() - t < 5 and landed == ["batches", "finish"]
    free.set()
    beat.join(5)


def test_a_beat_that_starts_while_the_client_closes_sends_nothing(monkeypatch):
    landed = []
    c, beat = beating_client(monkeypatch, lambda method, path, body=None, retries=4: landed.append(path.rsplit("/", 1)[1]) or {})
    c.record("r1", {})
    c._stop.wait = lambda s: False                                      # the wait ended just before close() set the stop
    c._stop.set()
    beat.start()
    beat.join(5)
    assert not beat.is_alive() and landed == [] and len(c.pending) == 1  # left for close()


def test_wait_while_paused(monkeypatch):
    c = make_client(monkeypatch, [])
    c._stop = shc.threading.Event()
    c.call = lambda *a, **k: pytest.fail("it must not call the hub")
    assert c.wait_while_paused() is True                        # not paused: returns at once
    c.settings = {"paused": True}
    assert c.wait_while_paused(timeout=0.05, poll=0.01) is False
    stop = shc.threading.Event()
    shc.threading.Timer(0.05, stop.set).start()
    assert c.wait_while_paused(stop) is False
    shc.threading.Timer(0.05, lambda: setattr(c, "settings", {"paused": False})).start()
    assert c.wait_while_paused(poll=0.01) is True
    c.settings = {"paused": True}
    c._stop.set()                                               # closed: settings are no longer refreshed
    assert c.wait_while_paused(shc.threading.Event()) is False


def test_flush_says_whether_it_sent_something(monkeypatch):
    c = make_client(monkeypatch, [])
    stored = hub_that_stores(c)
    assert c.flush() is False and stored == []
    c.pending.extend({"record_id": f"{i:04d}", "data": {}} for i in range(300))
    assert c.flush() is True and len(stored) == 2                # two calls
    c.record("bad", {"v": float("nan")})
    assert c.flush() is True and c.flush() is False              # the report of the bad record went out with the first of the two


class FlakyHub:
    """answers: what the hub does with each call, in order: an exception, or (status, text); then 200 {}."""

    def __init__(self, monkeypatch, *answers):
        self.answers, self.bodies, self.clock = list(answers), [], 0.0
        monkeypatch.setenv("SCRAPE_HUB_TOKEN", "x")
        monkeypatch.setattr(shc.time, "sleep", self.sleep)
        monkeypatch.setattr(shc.time, "monotonic", lambda: self.clock)
        self.auth = shc._Auth("https://hub.test")
        self.auth.s = self

    def sleep(self, s):
        self.clock += s

    def request(self, method, url, json=None, headers=None, timeout=None):
        self.bodies.append(json)
        a = self.answers.pop(0) if self.answers else (200, "{}")
        if isinstance(a, Exception):
            raise a

        class R:
            status_code, text = a

            def json(self):
                return globals()["json"].loads(self.text)
        return R()


@pytest.mark.parametrize("away", [shc.requests.ConnectionError("refused"), shc.requests.ReadTimeout("slow"), (502, "<html>"), (530, "error 1033")])
def test_a_hub_restart_does_not_end_a_task(monkeypatch, away):
    monkeypatch.setattr(shc._Auth, "HUB_WAIT_S", 300)
    hub = FlakyHub(monkeypatch, *[away] * 9)
    assert hub.auth.call("POST", "/api/v1/runs/5/claim", {}) == {} and 15 < hub.clock < 300
    hub = FlakyHub(monkeypatch, *[away] * 999)
    with pytest.raises((shc.requests.RequestException, shc.HubError)):
        hub.auth.call("POST", "/api/v1/runs/5/complete", {})
    assert 270 < hub.clock < 340


@pytest.mark.parametrize("path, answer", [("/api/v1/runs/5/heartbeat", shc.requests.ConnectionError("x")), ("/api/v1/pool/assign", (502, "")), ("/api/v1/runs/5/claim", (500, "")),
                                          ("/api/v1/runs/5/upload-urls", (503, '{"detail":"object storage is not configured on the hub"}'))])
def test_other_calls_and_answers_are_tried_four_times_as_before(monkeypatch, path, answer):
    monkeypatch.setattr(shc._Auth, "HUB_WAIT_S", 300)
    hub = FlakyHub(monkeypatch, *[answer] * 99)
    with pytest.raises((shc.requests.RequestException, shc.HubError)):
        hub.auth.call("POST", path, {})
    assert len(hub.bodies) == 4 and hub.clock == 7


def test_every_try_of_a_claim_or_batch_has_the_same_id_and_the_next_call_another(monkeypatch):
    hub = FlakyHub(monkeypatch, shc.requests.ReadTimeout("slow"), (200, '{"items": []}'), (200, '{"items": []}'), shc.requests.ReadTimeout("slow"))
    c = make_client(monkeypatch, [])
    c.call, c.project = hub.auth.call, "p"
    c.claim(), c.claim()
    c.record("a", {})
    c.flush()
    ids = [b["request_id"] for b in hub.bodies]
    assert ids[0] == ids[1] != ids[2] and ids[3] == ids[4] and len(set(ids)) == 3


def test_a_metric_that_is_no_number_does_not_block_the_run(monkeypatch, capsys):
    import decimal
    sent = []
    c = make_client(monkeypatch, [])
    c.call = lambda method, path, body=None, retries=4: sent.append(body) or {}
    for v in (float("nan"), float("inf"), "x", None, decimal.Decimal("NaN")):
        c.metric("bad", v)
    c.metric("ok"), c.metric("ok", decimal.Decimal("1.5")), c.metric("ok", True)
    c.flush()
    assert sent[0]["metrics"] == {"ok": 3.5} and capsys.readouterr().out.count("metric bad left out") == 5


def test_complete_says_which_items_the_run_lost(monkeypatch, capsys):
    c = make_client(monkeypatch, [])
    c.call = lambda method, path, body=None, retries=4: {"ok": True, "changed": 1, "not_held": ["b"]}
    c.complete(k for k in ["a", "b"])
    assert "1 of 2 items were not changed" in capsys.readouterr().out
