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
    c.call = lambda method, path, body=None, retries=4: {"urls": [{"path": u, "key": "proj/" + u, "url": "https://r2/" + u, "headers": {"Content-Type": "x"}} for u in urls]}
    monkeypatch.setattr(shc.time, "sleep", lambda s: None)
    return c


def test_upload_many_checks_the_storage_checksum_and_reports_hashes(monkeypatch):
    data = b"hello world"
    seen = []
    monkeypatch.setattr(shc.requests, "put", lambda url, data, headers, timeout: seen.append((url, headers)) or FakeResp(200, hashlib.md5(data).hexdigest()))
    c = make_client(monkeypatch, ["a/b.bin"])
    (r,) = c.upload_many([("a/b.bin", data, "application/octet-stream")])
    assert r["key"] == "proj/a/b.bin" and r["bytes"] == 11 and r["md5"] == hashlib.md5(data).hexdigest() and r["sha256"] == hashlib.sha256(data).hexdigest()
    assert seen == [("https://r2/a/b.bin", {"Content-Type": "x"})] and c.metrics["uploaded_files"] == 1 and c.metrics["uploaded_bytes"] == 11


def test_a_corrupted_upload_is_retried_then_succeeds(monkeypatch):
    data, calls = b"payload", []
    def put(url, data, headers, timeout):
        calls.append(1)
        return FakeResp(200, "deadbeef") if len(calls) == 1 else FakeResp(200, hashlib.md5(data).hexdigest())
    monkeypatch.setattr(shc.requests, "put", put)
    c = make_client(monkeypatch, ["x.bin"])
    assert c.upload_many([("x.bin", data, "a/b")])[0]["bytes"] == 7 and len(calls) == 2


def test_an_upload_that_keeps_failing_raises_and_counts_it(monkeypatch):
    monkeypatch.setattr(shc.requests, "put", lambda url, data, headers, timeout: FakeResp(403))
    c = make_client(monkeypatch, ["x.bin"])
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
        return {"urls": [{"path": f["path"], "key": "proj/" + f["path"], "url": "https://b2/" + f["path"], "headers": {}} for f in body["files"]]}
    c.call = fake_call
    monkeypatch.setattr(shc.requests, "put", lambda url, data, headers, timeout: FakeResp(200, hashlib.md5(data).hexdigest()))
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
