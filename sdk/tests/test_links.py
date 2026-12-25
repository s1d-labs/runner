"""Upload links (HubClient._links): when a thread waits for others to share its hub call, and how large a shared call can be."""
import pytest

from test_client import make_client, shc


def link_client(monkeypatch, calls):
    """A client whose hub answers after 50 ms with one link per file; calls gets the number of files of each call."""
    c = make_client(monkeypatch, [])

    def call(method, path, body=None, retries=4):
        calls.append(len(body["files"]))
        shc.threading.Event().wait(0.05)
        return {"urls": [f["path"] for f in body["files"]]}
    c.call = call
    return c


def in_threads(n, work):
    ts = [shc.threading.Thread(target=work, args=(i,), daemon=True) for i in range(n)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert not any(t.is_alive() for t in ts)


def test_a_lone_thread_does_not_wait_for_others_to_join_its_link_request(monkeypatch):
    calls = []
    c = link_client(monkeypatch, calls)
    c.LINK_WAIT = 3
    t0 = shc.time.time()
    assert [c._links([{"path": p}]) for p in "abc"] == [["a"], ["b"], ["c"]]
    assert calls == [1, 1, 1] and shc.time.time() - t0 < 2              # 9 s with the wait


def test_the_wait_is_on_while_two_threads_ask_and_off_again_after_link_alone(monkeypatch):
    c = link_client(monkeypatch, [])
    c.LINK_WAIT = 0.5

    def ask():
        t0 = shc.time.time()
        c._links([{"path": "x"}])
        return shc.time.time() - t0
    ask()
    in_threads(1, lambda i: ask())                                      # a second thread
    assert ask() >= 0.5
    c._link_shared -= c.LINK_ALONE + 1                                  # as if that was more than LINK_ALONE seconds ago
    assert ask() < 0.4


def test_16_threads_that_keep_uploading_share_their_link_calls(monkeypatch):
    calls, got = [], {}
    c = link_client(monkeypatch, calls)
    in_threads(16, lambda i: got.update({(i, r): c._links([{"path": f"{i}/{r}"}]) for r in range(4)}))
    assert got == {(i, r): [f"{i}/{r}"] for i in range(16) for r in range(4)}
    assert sum(calls) == 64 and len(calls) < 16


def test_a_shared_link_call_never_asks_for_more_files_than_the_hub_allows(monkeypatch):
    calls, got = [], {}
    c = link_client(monkeypatch, calls)
    in_threads(8, lambda i: got.update({i: c._links([{"path": f"{i}/{k}"} for k in range(120)])}))
    assert got == {i: [f"{i}/{k}" for k in range(120)] for i in range(8)}
    assert sum(calls) == 960 and max(calls) == 240                      # three requests would be 360 files, and the hub takes 300


def test_an_error_of_a_shared_link_call_reaches_every_thread(monkeypatch):
    c, calls, errors = make_client(monkeypatch, []), [], []

    def call(method, path, body=None, retries=4):
        calls.append(1)
        shc.threading.Event().wait(0.05)                                # as in link_client: else a thread can end before the next one starts
        raise RuntimeError("hub down")
    c.call = call

    def work(i):
        with pytest.raises(RuntimeError, match="hub down"):
            c._links([{"path": str(i)}])
        errors.append(i)
    in_threads(8, work)
    assert sorted(errors) == list(range(8)) and len(calls) < 8
