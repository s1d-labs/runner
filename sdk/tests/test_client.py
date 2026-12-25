import hashlib
import os
import sys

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
