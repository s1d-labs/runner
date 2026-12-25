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


def test_a_body_that_cannot_be_encoded_is_not_retried(monkeypatch):
    monkeypatch.setenv("SCRAPE_HUB_TOKEN", "x")
    slept = []
    monkeypatch.setattr(shc.time, "sleep", slept.append)
    with pytest.raises(shc.requests.exceptions.InvalidJSONError):
        shc._Auth("http://127.0.0.1:9").call("POST", "/x", {"v": float("nan")})
    assert slept == []


def test_flush_sends_all_failures_that_wait(monkeypatch):
    c = make_client(monkeypatch, [])
    stored = hub_that_stores(c)
    for i in range(1200):
        c.failure("page", i, "gone")
    c.flush()
    assert [len(b["failures"]) for b in stored] == [500, 500, 200]
