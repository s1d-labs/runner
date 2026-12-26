# scrape-hub-client changelog

Families install the client from the tag `sdk-stable`:
`scrape-hub-client @ git+https://github.com/s1d-labs/runner@sdk-stable#subdirectory=sdk` (in their workflows, for example
`check.yml` and `setup.yml`). A family's `requirements.txt` does not list the client: pool jobs install `./sdk` of the runner ref.
Changes are additive: a new version does not rename or remove names that families use.

## Tags and releases

Two kinds of tag mark versions of the client in this repository:

- `sdk-vX.Y.Z` (annotated): the commit of version X.Y.Z. It never moves. Use it to pin one exact version.
- `sdk-stable`: the newest version that ran well for some days. It moves forward only. Families pin this tag.

`main` can have changes that are not released yet. Do not install from `main` in a family repo.

To release a version:

1. Change `version` in `sdk/pyproject.toml` and add a section to this file. Run `python -m pytest sdk/tests`. Push to `main`.
2. Tag the commit and push the tag:

   ```sh
   git tag -a sdk-vX.Y.Z <sha> -m "scrape-hub-client X.Y.Z: <summary>"
   git push origin sdk-vX.Y.Z
   ```

3. Let the version run for some days (`scrape-check` and family check runs that install `@sdk-vX.Y.Z`). Then move
   `sdk-stable` to the same commit:

   ```sh
   git fetch --tags --force
   git tag -f sdk-stable <sha>
   git push -f origin sdk-stable
   ```

   Families get the new version at their next install. pip keeps an installed copy of the same version, so a version that
   changes code needs a new version number.

In a pool job, a pin in the family's setup (for example in `requirements.txt`) wins over `./sdk` of the runner ref when the
versions differ, and `runner/worker.py` then runs with the pinned client. For this reason family repos keep the client out of
`requirements.txt`.

Never move or delete an `sdk-vX.Y.Z` tag.

| Tag | Commit | Date |
|---|---|---|
| `sdk-v0.10.0` | `0908465` | 2026-11-12 |
| `sdk-stable` | `a53fc08` (client 0.10.0; worker counts proxy traffic through a local relay and reports it per lease; before: `5ed6bdc` 2026-11-15) | 2026-11-19 |

## 0.18.0 (not released)

Needs nothing from the hub: an older hub ignores the new fields. The parts marked (hub) work once the hub has the matching change.

- While the hub is away (no connection, or 502, 503, 504 and 520-530 from the proxy in front of it), the calls whose failure ends a task are
  tried for up to 5 minutes, with random waits: start of a run, `claim`, `complete`, `flush`, `close`, upload links. Before, it was 7 seconds,
  and a hub restart of 15 seconds ended every running task. `SCRAPE_HUB_WAIT_S` sets another time; `scrape-check` sets 0.
- `claim()` and `flush()` send an id that stays the same when the call is tried again (hub): a claim whose answer came too late gives the same
  items again, and a batch counts once.
- `hub.metric()` leaves out a value that is not a finite number, with a printed line. Before, it blocked every later batch of the run.
- `complete()` prints which items the run no longer holds (hub). `HubClient()` prints a warning when another client reports with the same
  `job_index` in the same workflow run (hub).
- `PoolClient.assign()` takes `exit_code` and `error`: how the worker's last task ended (hub).
- Worker: it sends the exit code and the last line of a task (hub), prints the hub's reason when it waits or ends, and stops a task whose proxy
  takes no connections and is down for the hub too (hub); the next assignment has another proxy.

## 0.17.0 (not released)

- `hub.failure()` and `hub.clear_failure()` put `kind` and `key` in a form the hub takes. Before, one refused failure (a kind with a
  capital letter or a space, a kind over 32 characters, an empty key) made every later `flush()`, `complete()` and `close()` of the run
  fail, and the counters and failures were lost. A kind is made lower case, other characters become `-`, and it is cut at 32
  characters; an empty key becomes `(empty key)`; a NUL character is left out. A kind and key that the hub takes are not changed. A
  detail that is not JSON (NaN, a datetime) is sent as text.
- `scrape-check` accepts `hub.complete(keys, "pending")` like the hub: the item goes back to the queue and the try does not count. Items
  given back are not "left claimed". When a run gives back every item, that is a WARN if it stored records, else a FAIL.
- Worker (`runner/worker.py`, not part of the client):
  - A process that a finished task left behind (a browser) no longer holds the worker for hours: after 60 s it is stopped.
  - A command that cannot start is a failed task (exit 127), and a git or setup command that takes too long is a failed one. Before,
    each of them ended the worker.
  - When a setup command fails after the family was fetched again, the checkout goes back and the next fetch tries again. Before, the
    new task ran without its packages. The workers of a job do this one at a time, and all of them get the new `scrape.json`.

## 0.16.0 (not released)

`scrape-check` in GitHub Actions asks the site of the tested project before it runs the task (its health check URL; 10 s to connect,
20 s to answer, a second try after 5 s). In a box nothing changes. No health check, or one on another host than `target`: with
`proxy` / `geo` the root of `target` is asked, without them nothing is asked.

- No answer, or 401 / 403 on the health check URL, and the project has `proxy` or `geo`: SKIP with a warning on the run, exit code 0.
  The last line says SKIPPED. The task was not run.
- No connection to the health check URL and the project has no `proxy` / `geo`: FAIL at once (before: FAIL after the
  task ran twice), because the pool runs the project from the same runners.
- Every other answer, a wrong host name, a TLS error, `--item`, or a proxy in the environment: the task runs as before.
- `--require-site` runs the task in every case.
- The test hub answers `known-records` like the hub, so a task that uses `HubClient.known()` passes `scrape-check`.

## 0.15.0 (not released)

Existing task scripts run unchanged. `scrape-check` is about 30 s faster for a script that sleeps 30 s while paused, and about 55 s
faster when the script uses `hub.wait_while_paused()`.

- `hub.wait_while_paused(stop=None, timeout=None)`: sleeps while the hub says paused, and goes on within a second after
  `hub.settings` says otherwise. It makes no calls to the hub. `stop` is an Event such as `stop_flag()`. True when work may go on,
  False when it ended early (stop, timeout, client closed). `LocalHub` has it too.
- `scrape-check` runs the task with a heartbeat of 1 s (`SCRAPE_HEARTBEAT_S`, 1 to 60), so the task sees the end of the test pause at
  once. Real runs keep the heartbeat of 30 s: the runner drops `SCRAPE_*` names from a project's env.
- `hub.close()` waits (at most 35 s) for a batch that the heartbeat thread is still sending. Before, the run could finish and the
  process exit before that batch arrived, and its records were lost.
- When sending a batch fails, the heartbeat is still sent (one try). When the heartbeat thread has just sent a batch, it leaves out the
  heartbeat call, because the hub treats a batch as one. The address check every 5 minutes is always sent.
- `hub.flush()` returns True when it sent something and False when nothing waited. Before, it returned None.

## 0.14.0 (not released)

Fewer, larger calls to the hub, and one bad record does not stop a run. No name changed.

- `record()` sends when 250 records or about 1 MB wait (before: 25 records). `flush()` sends what waits in calls of at most that size.
  `complete()`, `close()` and the 30 s heartbeat send what is left, as before. A family can go back with `HubClient.FLUSH_RECORDS = 25`.
- When one call of a `flush()` fails, only the records that are not stored yet wait for the next flush. The counters and failures go
  with the first call and are never counted twice.
- The records of a call are sorted by id, so two runs that write the same ids do not block each other. A repeated id keeps its last value.
- A record that cannot be stored (NaN, a datetime, half of a surrogate pair, or one the hub answers 422 for) is left out and reported:
  a line in the log, `hub.failure("record", <id>, <reason>)` and the metric `record_rejected`. Before, it stopped the run.
  **An item can now be "done" with a reported record missing.** The flush still raises when a run has more than 25 such records
  (`HubClient.MAX_REJECTED`) or more of them than records it stored; the good records are stored first.
- A flush with more than 500 failures or 2,000 cleared failures sends all of them; before, `close()` could leave some behind.
- `scrape-check` fails when a task's record was left out this way.

## 0.13.0 (not released)

- A call that the hub answers with 400, 409, 413 or 507 (bucket full) raises at once. Before, it was sent 4 times and raised after 15 s.
- A body that cannot be encoded (NaN) raises `requests.exceptions.InvalidJSONError` at once, not after 15 s.
- 429, other 5xx and network errors are still tried 4 times with waits of 1, 2 and 4 s. The wait of 8 s after the last try is gone.
- New `HubError`, a `RuntimeError` with `.status` (the HTTP code) and `.reason` (the start of the hub's answer). The text is
  `hub <path>: <code>` as before. `HubRejected` (401, 403, 404, 422) is a subclass of it. A 507 is a `HubError`, not a `HubRejected`.
- Test `getattr(e, "status", None)`, not the text and not `type(e) is RuntimeError`: that check no longer matches.
- A scraper that catches the 507 of `upload_many()` and goes on to the next page no longer waits 15 s each time. It must stop itself, or
  it fails its items, and asks the site for pages that cannot be stored, faster than before.

## 0.12.0 (not released)

`upload_many()` keeps its connections to storage open and sends the files of one call in parallel. Same arguments, same results in the
same order.

- Before, every file opened a new TLS connection. Now all threads of a client share the open ones, also between calls.
- In a call with several files, up to 3 helper threads (`HubClient.UPLOAD_HELPERS`, counted per client) work next to the calling thread.
  A call with one file starts no thread. The files of one call have no fixed order; the same path given twice stays in order. A file over
  8 MB goes alone, after the others.
- After a 429, 500 or 503, calls with several files wait and go on with half the helpers. Each 100 good uploads bring one back.
- When a file fails for good, the files not started yet are not sent; those under way are finished first, then the error is raised.
- A 403 on a link older than 10 minutes gets a new link. A broken connection is retried at once the first time.
- Code that replaced `requests.put` in a test to catch these uploads must replace `hub._storage.put` now.

## 0.10.0 (2026-11-12)

Helpers for code that was copied into many family repos. Nothing that existed before changed behaviour.

- `stop_flag(install=True)`: a `threading.Event` that SIGINT and SIGTERM set (the runner's "time is up"). The same Event on every
  call; `install=False` gives the Event without installing the handlers (for module level code that tests also import).
- `timed_request(hub, session, method, url, raise_errors=False, **kw)`, `timed_get(...)`, `timed_post(...)`: the request with the
  metrics the hub reads: `n_http`, `t_http_s`, `http_<code>` for each status other than 200, `hub.block()` for 403 / 429 / 503, and
  `http_error` + `hub.error()` when there is no answer (then None, or the exception with `raise_errors=True`). `timeout` is 30 s by
  default. `hub=None` gives no metrics.
- `count_request(hub, status, seconds)`: the same metrics for code that uses another HTTP client (httpx, Playwright).
- `LocalHub(project="local", threads=1, delay_ms=0, save_dir=None, items=None)`: a stand-in for `HubClient` in a task's `--local`
  mode. Counters in `.counts` (`errors`, `blocked` from `error()` / `block()`), records to stdout as JSON lines, uploads to
  `save_dir`, `claim()` from `items`.
- `ca_bundle(extra_pems=())` (also `scrape_hub_client.tls.ca_bundle`): path of a PEM file with certifi's roots and 13 public
  intermediate CA certificates that some Indian government servers do not send (`scrape_hub_client/certs/`, one per file). Use it
  as `session.verify`. Verification stays on.
- `scrape-check`: when setup writes every pool entry with `pool=False` (a paused family), "pool entries" is a WARN and no task runs
  (exit code 0). `--project NAME` runs that project's task anyway.
- Dependency `certifi` is now explicit (requests already needs it).

## 0.9.0 (2026-11-02)

`set_pool(proxy_only=[...])`; `set_probes` targets may say `"proxy": "IN"`.

## 0.8.0 (2026-11-01)

`set_pool(threads=, delay_ms=)`.

## 0.7.0 (2026-11-01)

`set_pool(proxy=)`; the runner gives a lent proxy to the task as `HTTPS_PROXY` / `HTTP_PROXY` / `SCRAPE_PROXY`.

## 0.6.0 (2026-10-30)

Server mode for pool servers; `set_pool(geo=)`.

## 0.5.0 (2026-10-25)

`scrape-check` and `scrape_hub_client.testhub.TestHub`.

## 0.4.0 and older (2026-10-25)

`set_pool`, `set_probes`, `PoolClient`, `HubClient`.
