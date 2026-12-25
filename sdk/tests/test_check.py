"""The local stand-in hub and scrape-check: a good family passes, broken ones fail with the right checks. No internet needed: the
"site" is a local HTTP server."""
import json
import socket
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scrape_hub_client import HubClient, HubRejected, check  # noqa: E402
from scrape_hub_client.testhub import TestHub  # noqa: E402


@pytest.fixture(scope="module")
def site():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            n = self.path.rsplit("-", 1)[-1]
            body = f"<html><li id='a{n}'>Item A{n}</li><li id='b{n}'>Item B{n}</li></html>".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


GOOD = '''
import os, re, sys, time, requests
from scrape_hub_client import HubClient
hub = HubClient(os.environ["SCRAPE_POOL_PROJECT"], job_index=int(os.environ["SCRAPE_JOB_INDEX"]), total_jobs=int(os.environ["SCRAPE_TOTAL_JOBS"]))
while True:
    if hub.settings.get("paused"):
        time.sleep(1); continue
    items = hub.claim(1, steal=True, retry_failed=True)
    if not items:
        break
    it = items[0]
    t = time.time(); r = requests.get(it["payload"]["url"], timeout=10)
    hub.metric("n_http"); hub.metric("t_http_s", time.time() - t)
    rows = re.findall(r"<li id='([^']+)'>([^<]+)</li>", r.text)
    for rid, title in rows:
        hub.record(rid, {"title": title})
    hub.upload_many([(f"pages/{it['key']}.html", r.content, "text/html")])
    hub.complete([it["key"]], "done", fetched=len(rows))
hub.close()
'''


def family(tmp_path, site, crawl=GOOD, name="demo"):
    d = tmp_path / name
    d.mkdir()
    (d / "scrape.json").write_text(json.dumps({"family": name, "setup": [], "tasks": {"crawl": ["python", "crawl.py"]}}))
    (d / "crawl.py").write_text(crawl)
    (d / "setup_family.py").write_text(textwrap.dedent(f'''
        from scrape_hub_client import register_project, seed_queue, set_pool, set_probes
        set_probes("{name}", [{{"name": "{name}:site", "url": "{site}/", "expect": "Item"}}])
        register_project("{name}-items")
        set_pool("{name}-items", "{name}", "crawl", target="127.0.0.1", env={{"SITE": "{site}"}}, probe="{name}:site")
        seed_queue("{name}-items", [{{"key": f"p-{{n}}", "payload": {{"url": "{site}/page-%d" % n, "expected": 2}}}} for n in range(1, 6)])
        '''))
    return d


def test_testhub_speaks_the_client_api(tmp_path, monkeypatch):
    hub = TestHub(store_dir=tmp_path / "up").start()
    monkeypatch.setenv("SCRAPE_HUB_TOKEN", "t")
    try:
        c = HubClient.__new__(HubClient)
        from scrape_hub_client import register_project, seed_queue, set_pool
        register_project("demo-x", hub_url=hub.url)
        set_pool("demo-x", "demo", "crawl", target="h", hub_url=hub.url)
        assert seed_queue("demo-x", [{"key": "a", "payload": {}}, {"key": "b", "payload": {}}], hub_url=hub.url)["added"] == 2
        c = HubClient("demo-x", hub_url=hub.url)
        items = c.claim(5)
        assert {i["key"] for i in items} == {"a", "b"}
        c.record("r1", {"x": 1}); c.metric("n_http")
        assert c.upload_many([("pages/a.txt", b"hello", "text/plain")])[0]["key"] == "demo-x/pages/a.txt"
        c.complete(["a", "b"], "done", fetched=1)
        c.close()
        assert hub.state["records"]["demo-x"]["r1"]["data"] == {"x": 1} and hub.state["metrics"]["demo-x"]["n_http"] == 1
        assert (tmp_path / "up/demo-x/pages/a.txt").read_bytes() == b"hello"
        with pytest.raises(HubRejected):
            set_pool("demo-y", "demo", "crawl", env={"GITHUB_TOKEN": "x"}, hub_url=hub.url)     # the runner would drop it
        with pytest.raises(Exception):
            c2 = HubClient("demo-x", hub_url=hub.url)
            c2.upload_many([("../escape", b"x", "text/plain")], attempts=1)
    finally:
        hub.stop()


def test_a_good_family_passes(tmp_path, site):
    d = family(tmp_path, site)
    t = time.monotonic()
    assert check.main(["--dir", str(d), "--items", "3", "--pause", "2", "--timeout", "120"]) == 0
    assert time.monotonic() - t < 25            # the task sees the end of the 2 s pause at once, not at a 30 s heartbeat
    rows = json.loads((d / ".scrape-check/report.json").read_text())
    assert not [r for r in rows if r["level"] in ("FAIL", "WARN")], rows
    assert (d / ".scrape-check/records.jsonl").read_text().count("\n") == 6


def test_ignoring_pause_and_metrics_fails(tmp_path, site):
    bad = GOOD.replace('    if hub.settings.get("paused"):\n        time.sleep(1); continue\n', "").replace(
        'hub.metric("n_http"); hub.metric("t_http_s", time.time() - t)', "pass")
    d = family(tmp_path, site, bad)
    assert check.main(["--dir", str(d), "--items", "2", "--pause", "3", "--no-rerun", "--timeout", "60"]) == 1
    failed = {r["check"] for r in json.loads((d / ".scrape-check/report.json").read_text()) if r["level"] == "FAIL"}
    assert "[run 1] waits while the hub says paused" in failed and "[run 1] claims the queue items" in failed


def test_unfinished_items_unstorable_records_and_unstable_ids_fail(tmp_path, site):
    bad = GOOD.replace("hub.record(rid,", "import uuid; hub.record(uuid.uuid4().hex,").replace(
        'hub.complete([it["key"]], "done", fetched=len(rows))', "hub.flush()").replace('{"title": title}', '{"title": float("nan") if rid == "a1" else title}')
    d = family(tmp_path, site, bad)
    assert check.main(["--dir", str(d), "--items", "2", "--pause", "0", "--timeout", "60"]) == 1
    failed = {r["check"] for r in json.loads((d / ".scrape-check/report.json").read_text()) if r["level"] == "FAIL"}
    assert {"[run 1] completes every item it claims", "[run 1] every record can be stored", "rerun keeps record ids"} <= failed


BACK = 'hub.complete([it["key"]], "pending", error="left for later")'
DONE = 'hub.complete([it["key"]], "done", fetched=len(rows))'


@pytest.mark.parametrize("change,code,level", [
    ((DONE, f'{DONE} if it["key"] != "p-2" else {BACK}'), 0, "PASS"),                   # one item is given back
    ((DONE, BACK), 0, "WARN"),                                                          # a capped test run: every item, after work on it
    (("    t = time.time(); r", f"    {BACK}; continue\n    t = time.time(); r"), 1, "FAIL"),     # nothing was tried
])
def test_items_given_back_are_not_left_claimed(tmp_path, site, change, code, level):
    d = family(tmp_path, site, GOOD.replace(*change))
    assert check.main(["--dir", str(d), "--items", "2", "--pause", "0", "--timeout", "60"]) == code
    rows = {r["check"]: r for r in json.loads((d / ".scrape-check/report.json").read_text())}
    assert rows["[run 1] at least one item done"]["level"] == level
    assert rows["[run 1] completes every item it claims"]["level"] == rows["[run 1] hub accepted every call"]["level"] == "PASS"
    assert "given back" in rows["[run 1] completes every item it claims"]["detail"]


def test_an_item_claimed_again_and_kept_is_left_claimed(tmp_path, site):
    d = family(tmp_path, site, GOOD.replace(DONE, f'{BACK} if it["key"] not in globals().setdefault("seen", []) else None; seen.append(it["key"])'))
    assert check.main(["--dir", str(d), "--items", "2", "--pause", "0", "--no-rerun", "--timeout", "60"]) == 1
    rows = {r["check"]: r for r in json.loads((d / ".scrape-check/report.json").read_text())}
    assert "left claimed: ['p-1'" in rows["[run 1] completes every item it claims"]["detail"]


def test_an_item_given_back_waits_again_and_the_try_does_not_count():
    hub = TestHub()
    hub.handle("POST", "/api/v1/projects/demo-x/queue", {"items": [{"key": "a"}]})
    run = f"/api/v1/runs/{hub.handle('POST', '/api/v1/runs', {'project': 'demo-x'})['run_id']}"
    for _ in range(2):
        assert hub.handle("POST", f"{run}/claim", {"project": "demo-x"})["items"] == [{"key": "a", "payload": {}, "attempts": 1}]
        hub.handle("POST", f"{run}/complete", {"keys": ["a"], "status": "pending"})


def test_bad_manifest_and_pool_entry_fail(tmp_path, site):
    d = family(tmp_path, site)
    (d / "scrape.json").write_text(json.dumps({"family": "demo", "tasks": {"crawl": ["python", "missing.py"]}}))
    assert check.main(["--dir", str(d), "--items", "1", "--timeout", "30"]) == 1
    failed = {r["check"] for r in json.loads((d / ".scrape-check/report.json").read_text()) if r["level"] == "FAIL"}
    assert "task crawl" in failed


# -- a site that does not answer this runner (GitHub Actions) ------------------------------------------------------------------------
@pytest.fixture
def dead_site():
    """dead_site(kind) -> url of a local "site": "closed" (nothing listens), "full" (connect timeout), "mute" (connects, no answer)."""
    socks = []

    def make(kind):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        if kind == "closed":
            srv.close()
            return f"http://127.0.0.1:{port}"
        socks.append(srv)
        srv.listen(0 if kind == "full" else 16)
        for _ in range(4 if kind == "full" else 0):                  # fill the backlog: the kernel drops the next connection attempts
            c = socket.socket()
            c.setblocking(False)
            c.connect_ex(srv.getsockname())
            socks.append(c)
        return f"http://127.0.0.1:{port}"

    yield make
    for s in socks:
        s.close()


@pytest.fixture
def status_site():
    """status_site(code) -> url of a local site that answers every request with this status."""
    servers = []

    def make(code):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(code)
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        servers.append(srv)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{srv.server_port}"

    yield make
    for s in servers:
        s.shutdown()


def run_check(tmp_path, monkeypatch, site, *args, proxy="", probe=True, actions=True):
    """scrape-check on the demo family: (exit code, did the task run, {level of the site row}); items always point at `site`."""
    monkeypatch.setattr(check, "SITE_TIMEOUT", (0.5, 0.5))
    monkeypatch.setattr(check, "SITE_WAIT", 0)
    monkeypatch.setenv("GITHUB_ACTIONS", "true") if actions else monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    d = family(tmp_path, site)
    f = d / "setup_family.py"
    text = f.read_text().replace('target="127.0.0.1"', f'target="{site.split("//")[1]}", proxy="{proxy}"')
    f.write_text(text if probe else text.replace('probe="demo:site"', "probe=None"))
    (d / "crawl.py").write_text(GOOD.replace("timeout=10", "timeout=1"))
    code = check.main(["--dir", str(d), "--items", "1", "--pause", "0", "--no-rerun", "--timeout", "60", *args])
    rows = json.loads((d / ".scrape-check/report.json").read_text())
    return code, any(r["check"].startswith("[run 1]") for r in rows), {r["level"] for r in rows if r["check"] == "site answers this runner"}


@pytest.mark.parametrize("probe", [True, False])
@pytest.mark.parametrize("kind", ["closed", "full", "mute"])
def test_silent_site_of_a_proxy_project_is_skipped_on_actions(tmp_path, monkeypatch, capsys, dead_site, kind, probe):
    assert run_check(tmp_path, monkeypatch, dead_site(kind), proxy="IN", probe=probe) == (0, False, {"SKIP"})
    out = capsys.readouterr().out.splitlines()
    assert [l for l in out if l.startswith("::warning ")] and out[-1].startswith("SKIPPED, the scraper was not verified")


@pytest.mark.parametrize("kind", ["closed", "full"])
def test_unreachable_site_of_a_plain_project_fails_at_once(tmp_path, monkeypatch, dead_site, kind):
    assert run_check(tmp_path, monkeypatch, dead_site(kind)) == (1, False, {"FAIL"})


@pytest.mark.parametrize("kind,probe", [("mute", True), ("closed", False)])
def test_plain_project_runs_the_task_when_the_site_is_slow_or_has_no_health_check(tmp_path, monkeypatch, dead_site, kind, probe):
    assert run_check(tmp_path, monkeypatch, dead_site(kind), probe=probe) == (1, True, set())


@pytest.mark.parametrize("args,actions", [(["--require-site"], True), ([], False)])
def test_no_skip_when_strict_or_outside_actions(tmp_path, monkeypatch, dead_site, args, actions):
    assert run_check(tmp_path, monkeypatch, dead_site("closed"), *args, proxy="IN", actions=actions) == (1, True, set())


@pytest.mark.parametrize("proxy", ["", "IN"])
def test_a_health_check_on_another_host_decides_nothing(tmp_path, monkeypatch, dead_site, site, proxy):
    """The health check url is dead, the host the task works on answers: the task runs and passes."""
    dead = dead_site("closed").replace("127.0.0.1", "localhost")
    real = check.run_setup

    def setup(d, *a):
        f = d / "setup_family.py"
        f.write_text(f.read_text().replace(f'"url": "{site}/", "expect"', f'"url": "{dead}/", "expect"'))
        assert dead in f.read_text()
        return real(d, *a)

    monkeypatch.setattr(check, "run_setup", setup)
    assert run_check(tmp_path, monkeypatch, site, proxy=proxy) == (0, True, set())


def test_a_second_try_counts(monkeypatch, status_site, dead_site):
    """A site that comes back between the two tries is a site that answers."""
    urls = [dead_site("closed")]
    monkeypatch.setattr(check, "SITE_WAIT", 7)
    real, slept = check.requests.get, []
    monkeypatch.setattr(check.time, "sleep", slept.append)
    monkeypatch.setattr(check.requests, "get", lambda url, **k: real(status_site(200) if slept else url, **k))
    assert check.ask_site(urls) == ("http", 200) and slept == [7]


def test_wrong_host_name_is_not_skipped(tmp_path, monkeypatch):
    assert run_check(tmp_path, monkeypatch, "http://no-such-host.invalid", proxy="IN") == (1, True, set())


def test_a_task_with_its_own_proxy_is_not_skipped(tmp_path, monkeypatch, dead_site):
    dead = dead_site("closed")
    assert run_check(tmp_path, monkeypatch, dead, "--env", f"HTTP_PROXY={dead}", proxy="IN") == (1, True, set())


@pytest.mark.parametrize("status,proxy,probe,want", [
    (500, "IN", True, (1, True, set())),            # a broken site is not a silent one
    (403, "IN", True, (0, False, {"SKIP"})),        # the health check url is refused from here
    (403, "IN", False, (1, True, set())),           # the root of a host says 403 for other reasons
    (403, "", True, (1, True, set())),
])
def test_a_site_that_answers_runs_the_task(tmp_path, monkeypatch, status_site, status, proxy, probe, want):
    crawl = 'r = requests.get(it["payload"]["url"], timeout=10)'
    monkeypatch.setitem(globals(), "GOOD", GOOD.replace(crawl, crawl + "; r.raise_for_status()"))
    assert run_check(tmp_path, monkeypatch, status_site(status), proxy=proxy, probe=probe) == want


def test_a_good_proxy_project_still_passes_on_actions(tmp_path, monkeypatch, site):
    assert run_check(tmp_path, monkeypatch, site, proxy="IN") == (0, True, set())
