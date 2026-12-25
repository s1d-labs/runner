import hashlib
import os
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
