Scweet is an MIT Python library. It reads tweets from X/Twitter through the private GraphQL API of X, the same
interface that the website uses. A user supplies their own X accounts and their own proxies. The state of the
accounts lives in SQLite.

> This document uses ASD-STE100 Simplified Technical English. All documents in this repository use it.

A user runs this library against their own accounts. A defect that loses data therefore costs them the data and
the time of the accounts, and a defect that blocks an account costs them money. Correctness and an honest message
come before a feature.

## Map

- `Scweet/` — the importable package. Every module is flat inside it, with no sub-package.
- `tests/` — 71 files and 622 tests. A pytest marker selects the level. `tests/fixtures/` holds the
  captured answers of X.
- `examples/` — short scripts that a reader can run.
- `docs/` — the pages that only the site holds: `index.md` and `guides/`. `docs_hooks.py` copies `DOCUMENTATION.md`,
  `CHANGELOG.md` and `CONTRIBUTING.md` into it at each build. `scripts/check_docs_site.py` fails when a page of the
  navigation is missing. Keep `docs/google345d2061a18e9895.html`: Google Search Console reads it to prove the
  owner of the site.
- `.github/workflows/tests.yml` — the only gate. It runs the unit tests on Python 3.9 to 3.14, on `ubuntu-24.04`,
  because `ubuntu-latest` (Ubuntu 26.04) has no build of Python 3.9. Each version runs to its end.

## The shape of a request

```
Scweet.search()            the public method, in client.py (Scweet.iter_search() streams the same run)
  Runner.run_search()      runner.py. It plans, then it starts the workers
    split_time_intervals()  scheduler.py. It divides the period into n_splits intervals
    queue.enqueue()         queue.py. One task for each interval
    acquire_leases()        repos.py. One account for each worker, from SQLite
    _supervise_workers()    runner.py. It replaces a worker that leaves while tasks remain
      ApiEngine.search_tweets()   api_engine.py. One page for each request
```

`iter_*` and `aiter_*` in `client.py` pass a page callback to the runner and ask it to keep no list
(`keep_tweets=False`): `streaming.py` turns the callback into a bounded queue, and the plain generator runs that
stream on its own event loop in a thread.

## Invariants. A defect in one of these is silent

- **An interval is planned one time, and a truncated chain continues.** `split_time_intervals` creates
  `max(n_splits, the count of accounts)` intervals before the run starts. When a chain ends on a full page with
  no cursor, X truncated it while tweets remain: `runner.py` continues from the time of the oldest tweet for a
  `Latest` search, and halves the range for a `Top` search, because a ranked range holds the same tweets.
  `scheduler_min_interval_s` and `max_interval_depth` bound both. Measured live on 2026-09-06: an order of
  20,000 tweets with the `Latest` sort filled about 90%, against about 21% before this behaviour.
- **A limit is a target and not a boundary.** Measured on 2026-09-04: a limit of 2,000 returned 2,340, which is
  17% above. The user owns the data, so the overshoot stays. Any code that bills for each item must not depend
  on the limit.
- **Both bootstrap paths read `https://x.com/home` with the cookies of an account that X accepts.** Measured
  2026-09-28: to an anonymous request, or to a revoked token, every page of X answers a redirect to
  `/i/jf/onboarding/web`, a login page of 16,852 bytes with no `main.js` reference and no `"ondemand.s"`
  marker, and `https://x.com` answers a shell of about 34,000 bytes with neither. Only an accepted cookie gets
  the full document of about 304,000 bytes with both. The scrape of the manifest and the bootstrap of the
  transaction id each need one of those markers, so `client.py` gives both the cookies of the newest usable
  account and the configured proxy, skips a row marked `unusable`, and the provider tries the next account
  when X rejects one. Without the transaction id, X answers 404 with an empty body for every request from
  every account, and that 404 describes our request and never the credentials.
- **A request never leaves without the transaction id, and an unsigned request never spends the account.**
  `TransactionIdProvider.generate` retries the build with a backoff, because the build needs a live page
  of X and a flaky network drops it. Each build fills `{session}` again, so a retry reaches a new exit IP.
  `api_engine._graphql_get` retries a 404 once after a `refresh()` of the id, on the same account. When the
  request still had no header and X answered 404 with an empty body, it returns `UNSIGNED_REQUEST_STATUS`
  (490, in `http_utils.py`) in place of 404. That status gives the account no cooldown, the task retries, and
  the worker keeps its account to take the retry, so a run with one account continues. A 404 with a valid
  header stays 404 and takes the transient cooldown. Measured 2026-09-14: with no header the fill was 0%;
  with it, 102%. Measured 2026-11-20 with one account and the first builds forced to fail: the run gave 0
  tweets and the account rested; with this rule the same run gave 100 of 100.
  A silent `None` from the builder once hid the cause of a whole failed run.
- **Each path that builds a session fills the `{session}` placeholder of the proxy.** `account_session.py`
  holds `fill_proxy_session_placeholder`, and the check on lease, the bootstrap of the transaction id, and the
  bootstrap of the cookies each call it. A literal `{session}` is not a valid session name: measured
  2026-09-09, the provider answered HTTP 407 for 15 of 15 checks and the run stopped before it reached X.
- **A request that fails in the network retries only from a new exit IP.** With `{session}` in the proxy URL,
  `api_engine._graphql_get` retries up to `network_error_retries` (2) times on the same account, and
  `repin_proxy_session` in `account_session.py` fills `{session}` again on the same session, so the cookies stay.
  A URL without `{session}` returns 599 at once, because its next request reaches the same exit. Measured
  2026-10-22 on a residential provider: 5 of 30 fresh sessions timed out, and a session that failed once failed
  again, 6 of 6. Two static datacenter proxies answered 60 of 60. Without the retry, a profile timeline lost its
  one user lookup and reported the target complete with 0 tweets.
- **A search continues through the rate-limit window of X.** A worker leaves its account at the margin of the
  window and after an error. While tasks remain, `_supervise_workers` leases a replacement, and when every account
  rests for the rate limit it waits for the first one, up to `run_wait_max_s` (1200s). Measured offline on
  2026-12-01: one account and `limit=5000` returned 960 tweets and no error without it. It never waits for an
  account that rests after a network or an auth failure: with no network, that wait turned an error of a few
  seconds into one of six minutes.
- **A status that names the account moves the interval, and never fails it.** 401, 403, a signed 404, a lock (423)
  and a refused search (471, `SEARCH_REFUSED_STATUS`) retry on another account (`_MOVE_TO_ANOTHER_ACCOUNT_CODES`).
  X refuses the search of an account with HTTP 200, an error on the timeline, and no timeline (captured 2026-11-21,
  `tests/fixtures/search_refused_real.json`); `_is_refused_search` maps it. A lock and a refusal keep a reusable
  status, so the account returns after its rest.
- **Only verify_credentials sees a suspension.** X still shows a suspended user its own profile, so the self-lookup
  of `probe_account_alive` says "alive". After a 401, a 403, a 404 or a refusal, the runner asks `account_state`,
  and a suspended account rests `suspended_cooldown_s` (7 days). Measured live on 2026-12-02: X answered the search
  of a suspended account with 404 and an empty body.
- **Every failure of an account gives it a rest, or the supervisor leases it again at once.** A worker that leaves
  with a status that `compute_cooldown` does not rest (a 407 of the proxy check was one) comes back on the next
  lease, for ever. A failed proxy check therefore rests the account as a network failure (599).
- **One account keeps one exit IP.** `fill_proxy_session_placeholder` gives an account the same `{session}` token
  at each build, and the page loads of x.com for the transaction id and the manifest use the proxy and the token of
  the account whose cookies they send. Only `new_exit=True`, after a network failure, moves the account. One session
  at several IPs is the pattern of a stolen cookie.
- **An API call is a fetch, not a page load.** The defaults of the impersonated Chrome are a navigation.
  `API_FETCH_HEADERS` in `account_session.py` replaces them, and a value of `None` removes a default of curl_cffi
  (measured on 0.14, 0.15 and 0.17 with a local echo server). The user agent and the client hints stay those of
  curl_cffi, so they match the TLS handshake.
- **A method never turns a refusal into `[]`.** `_raise_when_refused` in `client.py` raises when the status is not
  200 and no row came. A status of 200 with no row stays `[]`: that is real data.
- **A run waits a bounded time for a cooldown before it fails.** When every account holds a cooldown, the run
  waits up to `pool_wait_max_s` (120s) and retries every `pool_wait_poll_s` (5s), because a cooldown expires.
  It ends with `AccountPoolExhausted` only after the wait. It does not wait when no account can return in that
  time (`next_available_at` in `repos.py`), so a pool with no usable account fails at once. Set
  `pool_wait_max_s` to 0 to fail at once.
- **The daily caps bound one account.** `daily_requests_limit` is 300 and `daily_tweets_limit` is 6,000. One
  account therefore delivers up to 6,000 tweets in a day with the defaults. A run that needs more in one day
  needs more accounts, or an explicit higher cap.
- **The limiter paces to the window of X, not to the gap between two requests.** `TokenBucketLimiter` holds
  `window_request_limit` (50) tokens and refills over `rate_limit_window_s` (900s), and it starts full, so a
  short run bursts and waits nothing. `min_delay_s` (1.0) is only a floor, so a burst does not arrive at wire
  speed. X counts the total inside the window, and an even pace made a run of 400 tweets take 373 seconds in
  place of 41. `requests_per_min` is deprecated and the limiter ignores it.
- **X permits about 50 search requests for each account in each 15 minutes.** Measured on 2026-08-31:
  the header `x-rate-limit-limit` was 50 and request 51 answered 429. The graph endpoint of the followers also
  allows 50, and X restricts an account there more easily, so `relationship_window_request_limit` holds 45.
  Give a measurement if you change a rate.
- **A search sorts by `Latest` by default.** `Top` is a ranked selection and its pages repeat: measured
  2026-09-06, an order of 20,000 with `Top` returned about 1,900 unique tweets. Do not offer `Top` for a volume
  order.
- **An account costs money and a user cannot replace one quickly.** Any code that gives an account a long
  cooldown must first separate a dead account from a bad request. When the cause is unknown, apply a short
  cooldown.
- **A phrase in `AUTH_FAILURE_MESSAGES` describes the session and never one tweet.** `api_engine.py` tested the
  substring `"auth"`, and the word `author` contains it, so `"Tweet author restricted who can reply"` mapped to
  401 and `cooldown.py` removed the account for 30 days. For the same reason the list holds no `"not authorized"`
  and no `"authorization: denied"`: X sends both for one tweet of a protected account. A code in
  `AUTH_FAILURE_CODES` needs a captured answer of X. The set holds 32 and 89 only.
- **X can refuse with HTTP 200.** A locked account answers 200 with an empty list and code 326 in the body,
  with a bounce to `https://x.com/account/access`. Captured 2026-09-07. `ACCOUNT_LOCKED_CODES` maps that code
  to status 423, and `cooldown.py` rests the account for `locked_cooldown_s` (1 hour) with the reason `locked`,
  because only the user can clear the lock. Without that branch the answer counts as a successful empty page.
- **The package ships `py.typed` since 5.8.0.** A type checker of a project that uses Scweet therefore
  reads the annotations of the library. Keep the marker in `package_data` of `setup.py`, or the wheel
  loses it silently.

## Commands

```bash
pip install -e . -r requirements-dev.txt
pytest tests/ -q                              # every test
pytest tests/ -q --ignore=tests/test_integration.py    # what CI runs
pytest tests/test_runner.py -q                # one file
python -m Scweet --help                       # the CLI
```

## Conventions

- **All configuration is in `Scweet/config.py`, in one `ScweetConfig` class.** Each field is flat and it holds
  a default. Do not put a fixed parameter value in `runner.py` or `api_engine.py`.
- **Do not add an argument to `Scweet.__init__`.** The constructor already carries 11. The plan is to narrow
  this surface and not to grow it.
- **A public method returns data. It does not print and it does not exit.** A caller decides what to do with an
  error.
- **A new public method of the client arrives with its CLI subcommand, in the same commit.** A new keyword of a
  method arrives with its flag. `tests/test_cli_parity.py` compares the two surfaces and fails otherwise. A
  method or a keyword that belongs to the library only goes in the map of that file with its reason.
- **An error message names a cause and an action.** "No eligible accounts" tells a user nothing they can act
  on. "Every account is on a cooldown for N seconds. Add an account, or wait." does.
- **Never write a secret to a log or to an output file.** An `auth_token`, a cookie, a password, and a 2FA
  secret each identify a real account of a real person.
- **A default must be safe for a first run and honest about its cost.** A default that silently returns 600
  tweets is worse than a default that returns an error which explains the cap.

## Testing

A change is complete when a test fails without it.

- Prove a new guard is necessary: remove the guard and confirm that the test fails.
- **Never invent the shape of a response from X.** Take a fixture from a real response. A fixture that is more
  simple than the real data gives a false result.
- `tests/test_integration.py` needs real accounts and CI skips it. A change to the engine must still run it
  locally.
- **The gap that matters:** no test asserts that a run across several intervals collects what it asked for. That
  is why the fill of 23.5% reached a released version.

## Git

- The subject of a commit is `<area>: <a sentence in lower case that describes the change in behaviour>`. The
  area is one of `engine`, `accounts`, `api`, `cli`, `docs`, `ci`, `deps`, or `packaging`.
- The subject states the new fact that a user sees. Write `engine: a run divides an interval that still holds
  tweets`. Do not write `fix pagination`.
- The body gives the reason: what was not possible before, what happens now, and each number that you measured.
- One commit for each change in behaviour, including its tests and its documents.
- `CHANGELOG.md` carries a line for each release that a user can act on.
- A fix for a reported defect names the issue in the body of the commit, as `Closes #197` or `Refs #197`,
  and in its line of `CHANGELOG.md`. The subject stays a sentence about the behaviour, and a test name never
  holds the number.

## For agents

- Read the nearest `AGENTS.md` before you change the code in a directory.
- An `AGENTS.md` file describes only the current state. A reason belongs in `docs/decisions/`. The history is in
  git.
- A change to a public signature, a default, or a behaviour also updates the `AGENTS.md` files and
  `DOCUMENTATION.md` in the same commit.
- **Measure before you claim.** Run a command and give its output. A claim about the behaviour of X or about the
  speed of this library needs a number and a date.
