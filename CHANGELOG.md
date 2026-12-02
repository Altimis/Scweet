# Changelog

> The reference of each version: **[altimis.github.io/Scweet](https://altimis.github.io/Scweet/)** <!-- github-only -->

All notable changes to this project are documented in this file.

## [5.9.0] - 2026-12-02

A run now delivers what X has, or an error that names the cause, and every large method can yield its rows one at a time. Two defaults change behaviour, each to treat a defect: a search waits for the rate-limit window of X (`run_wait_max_s`, set `0` for the earlier stop), and a method raises where it returned `[]` for a refusal.

### Added

- **Streaming twins of the large methods.** `iter_search`, `iter_profile_tweets`, `iter_profile_media`, `iter_followers`, `iter_following` and `iter_verified_followers` yield each row as its page arrives, and the async twins `aiter_*` do the same with `async for`. The run holds no list of its rows, so the memory stays flat for any `limit`. A `break` stops the run and releases its accounts before the loop ends, and the run never reads more than `stream_buffer_pages` pages ahead of the consumer. With `save=True`, each page goes to the file as it arrives, so a crash keeps every page before it. The plain generator also works in Jupyter. The CLI commands of these six methods use them, with the same output.

### Added (opt-in)

- **`show_sensitive_content=True`** turns off "Hide sensitive content" in the search settings of each account before its first search, so a search and the replies of a tweet include the posts that X hides. It changes a setting of your account, so it is off by default.
- **`young_account_ramp=True`** ramps the search of an account that Scweet uses for the first time, over 14 days. The stages are starting values, not a measurement.

### Changed

- **Version ranges for the dependencies.** `curl_cffi>=0.10,<1`: 0.10 is the first version where the library can remove a header of a page load (measured on 0.7.4 to 0.17). Upper bounds for `sqlmodel`, `SQLAlchemy`, `pydantic` and `XClientTransaction`, and lower bounds for `python-dotenv` and `beautifulsoup4`.
- **The documents say that every user row carries `raw`.** Follower, following and user-info rows always held the full payload under `raw`, and the CSV held it too, while the documents said "only with `raw_json=True`". The rows do not change; `raw_json` stays accepted.

### Fixed

- **A search no longer ends at the first rate-limit window.** X allows 50 searches in 15 minutes for each account. A run leased its accounts once, and a worker left its account at the margin of the window, so one account and `limit=5000` returned 960 tweets and no error. Now the run leases a replacement while work remains, and when every account rests for the rate limit it waits for the first one to return, up to `run_wait_max_s` (20 minutes), and logs when. It does not wait for an account that rests after a network or an auth failure.
- **A refused search no longer reads as "no more tweets".** X refuses the search of an account with HTTP 200, an error on the timeline, and no timeline. That answer counted as an empty page. Now it rests the account `search_refused_cooldown_s` (6 hours), and the interval moves to another account.
- **A signed 404 and a lock no longer lose the interval.** Both failed the interval at once, also when another account was free. Now the interval moves to another account, as after a 401 or a 403.
- **A locked account returns after its rest.** The status of a lock was not reusable, so the account never returned to the pool, also after the user unlocked it.
- **A suspended account rests and says why.** X still shows a suspended user its own profile, so the self-lookup said "alive" and the account came back after each short cooldown. After a refusal, a 404, a 401 or a 403, Scweet now asks `verify_credentials` (a live check of 2026-12-02 saw X answer the search of a suspended account with 404 and an empty body); a suspended account rests `suspended_cooldown_s` (7 days), and the log names the suspension.
- **No method turns a refusal into an empty list.** `get_followers`, `get_following`, `get_verified_followers`, `get_profile_tweets`, `get_profile_media`, `get_user_info`, `get_tweet_replies`, `get_reposters` and `search_users` returned `[]` when X refused or no account was usable. Now they raise `EngineError` with the status, or `AccountPoolExhausted`, as `search` does. An answer of X with no row and status 200 stays `[]`.
- **A profile continues on another account when X stops the first one.** In a profile timeline or a follower list, a 429, an auth error or a lock ended that profile with the rows it had, and no error, while another account was free. Now the cursor moves to another account, up to `max_account_switches` times.
- **A resume continues every open interval.** A search runs several intervals in parallel, but its checkpoint held one cursor that each interval wrote over: a resume continued the last writer, lost the progress of the others, and never planned the first intervals again. The checkpoint was also written only when the first run had `resume=True`, its key ignored the filters (`from_users=["alice"]` and `["bob"]` shared one), and the default dates of the day entered the key. Now every search keeps one checkpoint with each open interval and its cursor, keyed on the whole request, and `resume=True` continues exactly those intervals. A checkpoint of an earlier version still starts a resume.
- **`get_profile_tweets`, `get_profile_media` and the follower methods resume.** They accepted `resume=True` and ignored it. Now each unfinished profile keeps its cursor, and `resume=True` continues it.
- **The daily cap holds inside a run.** The cap of an account was checked only when a run took the account, so a long follower list kept one account past it. Now the run hands the work to another account when one reaches its cap.
- **An ad is never a row.** The replies of a tweet held the promoted tweets that X puts in a module of replies: 5 of 42 rows in one real page.
- **A search sends the switches of the web client of X.** It sent the switches of every operation, with the values of the bundled manifest: compared with a request of the web client, 9 of its 42 switches were missing, 3 were extra and 5 had another value. Now a live read of X gives SearchTimeline its own list, with the values of the logged-in user, in the order of X, and the search sends `withQuickPromoteEligibilityTweetFields` as the web client does. The live read now refreshes itself once a day (`manifest_auto_refresh_s`).
- **A save name keeps its dots.** `save_name="elon.musk"` and `"elon.dev"` both wrote to `elon.csv`, and the default name of a query with a dot lost its end. Only `.csv` and `.json` count as an extension now.
- **One slow answer of the proxy check does not end a run.** With `proxy_check_on_lease` (on by default), one timeout of the exit ended the run with 0 tweets, and the next requests through that exit answered. The check now tries twice. A failed check also rests the account as a network failure does: a 407 left the account with no rest, and the run leased it again at once.
- **A split interval counts as open work.** When X ends a chain while tweets remain, the run splits the interval. A child that never ran left the run "completed", and the run deleted its resume checkpoint.
- **`since:` and `until:` inside the query split the run.** Every interval sent the same window, so the run read the same pages several times. The operators now become the bounds of the run.
- **The user-info and timeline paths respect the window of X.** They had no limiter. After a 429, the user-info path sent every later handle from the same account, and both paths released the account with no cooldown. Now they pace to `profile_window_request_limit`, stop an account at a 429, a refusal or a lock, rest it, and continue on another account.
- **An account sends its API calls as the web client does.** The calls carried the headers of a page load of Chrome (`sec-fetch-mode: navigate`, an HTML `accept`, `upgrade-insecure-requests`), the language `en` for every account, and the home page as the referer of a search. Now they carry the headers of a fetch, the language of the `lang` cookie of the account, and the search page as the referer. The page load of x.com for the request signature no longer sends the headers of an API call.
- **An account keeps one exit IP.** A proxy URL with `{session}` gave an account a new random token at each session build, and the page load of x.com for the request signature left through the global proxy with another token. One session at several IPs is the pattern of a stolen cookie. Now each account keeps one token for its API calls and its page loads, and moves to a new one only after a network failure of its exit.
- **The sync methods work in Jupyter.** They called `asyncio.run`, which refuses to start where an event loop already runs.
- **A pool with no usable account fails at once.** It waited `pool_wait_max_s` (120 s) for a cooldown that could not end.
- **Two processes on one state file never lease one account.** The lease is now a conditional update.
- **A refreshed manifest outlives its TTL.** One hour after `refresh_manifest()`, the engine used the bundled query ids again, and X answered 404.
- **Workers that start together build the request signature once.** Each built it, and each build loaded x.com with the cookies of an account.

## [5.8.3] - 2026-11-20

A failed build of the request signature no longer ends a run, and a save never mixes two kinds of row in one file. No method, no setting and no default of 5.8.2 changes: a saved file keeps its name, and only a save of another kind of row goes to a file of its own. An unsigned request now reports the status `490` in place of `404`.

### Fixed

- **A save never mixes two kinds of row in one file.** The default name of a saved file of a profile method is the handle, for example `NASA.csv`, and every save appends. So `profile-tweets NASA`, `followers NASA` and `following NASA` with `--save` put rows of three shapes into one file. The default name does not change. Now a save whose rows are of another kind than the rows already in the file goes to a file named after the operation, for example `NASA_followers.csv`, and the log names that file. A second save of the same kind still appends to `NASA.csv`.
- **A failed build of the request signature no longer ends a run with one account, and the account no longer rests for it.** When Scweet could not build the `x-client-transaction-id` header, X answered 404 to the request, and that 404 gave the account a cooldown and ended the task with no retry. A run with one account then ended with 0 tweets, and the next call raised `AccountPoolExhausted` until the cooldown ended. Now such a request reports the status `490`, the account takes no cooldown, and the task retries on the same account. Each new build of the signature also reaches a new exit IP when the proxy URL holds `{session}`, where every attempt used the same exit before. A 404 to a request that carried the header keeps its earlier treatment.

## [5.8.2] - 2026-10-22

A proxy with `{session}` now replaces an exit IP that fails, so one dead exit no longer costs a profile its rows. Every change is additive: no method and no default of 5.8.1 changes, and one field is new.

### Fixed

- **With `{session}` in the proxy URL, a proxy timeout no longer ends a profile timeline, a follower list or a lookup with no rows.** These paths send each request on one session of one account, and a request that failed in the network returned 0 rows at once. The profile timeline also reported the target as complete. A residential exit IP that times out stays dead for its session, so a plain repeat fails again. Now, when the proxy URL holds `{session}`, a request that fails in the network retries on the same account up to `network_error_retries` times (default 2). Each retry uses a new session token, so it leaves from a new exit IP, and the session keeps its cookies. A proxy URL without `{session}`, for example a static datacenter proxy, keeps the earlier behaviour.

## [5.8.1] - 2026-09-28

X now serves the page that the request signature needs only to a request with the cookies of an account that X accepts. This release follows that change. Every change is additive: no method, no field and no default of 5.8.0 changes.

### Fixed

- **A fresh `auth_token` works again when the state file also holds an old one** (#197). The bootstrap of the `x-client-transaction-id` header read the first account row of the state file, with no check. A row with a revoked token stays in the file as `unusable`; X answers its login page to that row, the header was never built, and every request of the fresh account answered 404. The bootstrap now skips a row marked `unusable`, reads the newest usable account first, and tries the next account when X rejects one.
- **A rejected `auth_token` names itself** (#197). X answers its login page to a token that it does not accept, and that page still sets cookies. The import counted those cookies as a success and stored the reason `missing_csrf`. The reason is now `rejected_auth_token`, the warning says what to do, and a run that fails on 404 without the header explains the cause in its summary instead of ending as an expired cookie.
- **`manifest_scrape_on_init=True` and `refresh_manifest()` give a manifest that X accepts** (#197). The scrape opened a session with no cookies and no proxy, and X answers its login page to such a request. It also extracted the feature switches of each operation and then stored the defaults in their place; with a fresh query id, X answers 404 to a request whose switches are not the ones the operation declares. The scrape now sends the cookies of a usable account, uses the configured proxy, and keeps the switches of each operation.

## [5.8.0] - 2026-09-15

This release removes the silent failures that a user could meet, makes the first run obvious, and adds the newest versions of Python. Every change is additive: no method, no field and no default of 5.7.x changes.

### Fixed

- **A run no longer fails silently when the request signature cannot build.** X answers HTTP 404 for a GraphQL request without the `x-client-transaction-id` header, and that 404 describes the request, not the account. The build of that header needs a live page of X; a transient network failure of that page left the header absent, and the run then rested the accounts one by one until it ended with no clear cause. Now the build retries with a backoff, a 404 rebuilds the header and retries the request on the same account before any cooldown, and a request that still cannot carry the header logs the reason.
- **A wrong or expired `auth_token` now reports at once.** Before, the constructor gave no warning and the first call failed with a message about cooldowns. The provisioning now counts the usable accounts, and the constructor warns when none is usable and names the likely cause.
- **A `cookies_file` accepts every shape that an inline `cookies=` accepts**, including a file exported by a browser cookie extension. The two paths now share one loader, so the same data gives the same accounts.
- **`get_tweet_info`, `get_trending` and `get_user_info(user_ids=...)` raise a clear error on a refusal.** A missing or deleted item still gives no row and no error, but a transport failure or a non-200 status no longer returns a silent empty list.

### Added

- **Python 3.13 and 3.14 are supported and tested.** The test suite runs on Python 3.9 through 3.14.
- **The package ships `py.typed`.** A type checker of a project that uses Scweet now reads the type hints of the library.
- New `ScweetConfig` fields for the request signature: `transaction_init_attempts` (3), `transaction_init_backoff_s` (1.5), and `request_404_retries` (1). A `TransactionIdProvider.refresh()` method rebuilds the header on demand.

### Changed

- The README quickstart and the documentation teach the same first path: one `auth_token`, one call, one result. The quickstart code block runs as written, with no placeholder proxy. A test pins the two documents to the same first path.

## [5.7.0] - 2026-09-14

The read surface grows from 6 operations to 13, and the query-id refresh now covers every one of them. Every change is additive.

### Added

- **`get_tweet_info(tweet_ids)`** — full tweet records for ids you already hold, up to 50 ids in one request. A deleted id gives no row and no error.
- **`get_tweet_replies(tweet_id, limit=...)`** — the replies under one tweet, as full tweet records, without the focal tweet itself.
- **`get_reposters(tweet_id, limit=...)`** — the accounts that reposted one tweet, as user records.
- **`get_user_info(user_ids=[...])`** — profile lookup by numeric id, up to 100 ids in one request; combines with lookup by username. When X refuses the id endpoint for a connection (it answers HTTP 403 there at times), the call raises an error that names the refusal and the username alternative, instead of returning an empty list.
- **`search_users(query, limit=...)`** — the "People" tab of a search, as user records.
- **`get_trending()`** — the trends of the explore page: the name, the context line with the post count, and the raw item.
- **`get_profile_media(users, limit=...)`** — only the tweets of a profile that carry an image or a video.
- **`get_profile_tweets(..., include_replies=True)`** — the timeline with the replies of the profile included.
- **`refresh_manifest()`** and the CLI command **`scweet refresh-manifest`** — read fresh GraphQL query ids from the live bundles of X at any moment, and report each id that rotated. A stale id answers 404 for every request, so call this when requests start to fail.
- Every new method has an async twin and a CLI subcommand: `tweet-info`, `tweet-replies`, `reposters`, `search-users`, `trending`, `profile-media`, `profile-tweets --include-replies`, `user-info --ids`.

### Changed

- **The query-id scrape now reaches the operations that `main.js` does not carry.** Some operations live in lazy chunk files. The scrape reads the chunk maps that the page of X embeds, sweeps the likely chunks first, and stops at the find — measured: the missing id was found within 9 small fetches. Before, an id outside `main.js` could never heal.
- The bundled default ids were refreshed from the live bundle on 2026-09-13, and each new endpoint ships with its measured request allowance.

## [5.6.0] - 2026-09-13

Every change below is additive. A script written against 5.5.x reads the same values from the same fields.

### Fixed

- **A profile reported 0 followers, 0 following and 0 tweets.** X stopped sending the flat `legacy` object of a user and moved the counts into `relationship_counts`, `tweet_counts` and `action_counts`. The parser read only the old place, so `get_user_info`, `get_followers`, `get_following` and `get_verified_followers` returned a zero for every count. Captured 2026-09-13: one profile with 241,659,598 followers reported 0. The parser now reads the old place first and the new nodes after it, so an older answer of X keeps working. A real zero stays a zero.
- A profile record now carries its banner image again, and the links inside the bio, for the same reason.

### Added

- **`get_verified_followers()` / `aget_verified_followers()` and the CLI command `verified-followers`.** The engine already supported the endpoint of X for the verified followers of a profile, and no public method reached it.
- **A tweet record carries the fields that X already sends:** `views`, `quotes`, `bookmarks`, `lang`, `hashtags`, `mentions`, `urls`, `in_reply_to_tweet_id`, `in_reply_to_user`, `is_quote` and `is_retweet`. No extra request: the data was in the `raw` payload of every row.
- **`quoted_tweet` and `retweeted_tweet`** hold the embedded tweet as a full tweet record, one level deep. `embedded_text` keeps its old value, which is the truncated text that X sends, so it can be shorter than the `text` of the nested record.
- **`media.video_links`** holds the highest-bitrate MP4 of each video. An `m3u8` playlist is a stream index and not a file to save, so it is left out.
- A user record carries `identity_verified`, `pinned_tweet_ids` and `description_urls`.

### Changed

- A count that X does not send reads `None` instead of `0`, so a caller can tell "unknown" from "zero". The counts `likes`, `retweets` and `comments` keep their old default of `0`.

## [5.5.1] - 2026-09-13

### Fixed

- `beautifulsoup4` is now a declared dependency. Two modules import `bs4`, and the package arrived only through a transitive dependency, so one dependency-resolver change could break a fresh install.
- The license badge in the README opens the tracked license file. The old link answered 404.
- The FAQ names the release of the last live verification instead of a fixed month.

### Changed

- The test dependencies are declared in `requirements-dev.txt`. Before, a contributor who installed the package and ran `pytest` saw 5 async tests fail, because `pytest-asyncio` was installed only inside CI. `pip install -e . -r requirements-dev.txt` now installs everything the suite needs.
- The repository no longer tracks IDE settings.

## [5.5.0] - 2026-09-09

A search works again. Released 5.4.0 returned HTTP 404 for every search, from every account, because X
changed the page that the library reads to bootstrap itself. This release repairs that, and it raises the
defaults that made a first run smaller and slower than the accounts allow. Every change below is verified
with a live run against real accounts.

### Fixed

- **A search works again. Upgrade from 5.4.0 and 5.3: in those versions every search returned HTTP 404 from every account, and the library could not repair itself.** Both bootstrap paths read `https://x.com`, which answers a short shell page: it holds no `main.js` reference and no `"ondemand.s"` marker. So the manifest scrape found no bundle and kept a stale query ID, and the transaction-ID bootstrap built no `x-client-transaction-id` header. X answers 404 when that header is absent. Both paths now read `https://x.com/home`, and the six bundled query IDs are refreshed. The failure looks like a dead account, and it is not: a 404 from every account describes the request, not the credentials.
- A proxy URL that carries a `{session}` placeholder works on every path. The proxy check on lease, the transaction-ID bootstrap, and the cookie bootstrap from an `auth_token` each sent the literal text `{session}` as the proxy user name, and a provider answers HTTP 407 for that name. Only the account session builder replaced it.
- A locked account is no longer read as a successful empty page. X locks an account behind a human challenge and answers HTTP 200 with code 326 in the body. The engine now maps that answer to a `locked` status, rests the account for `locked_cooldown_s` (default 1 hour), and logs the unlock page (`https://x.com/account/access`). Before, the locked account stayed in rotation and silently returned nothing.

### Changed

- The daily caps per account rose: `daily_requests_limit` from 30 to 300, `daily_tweets_limit` from 600 to 6,000. The window limiter still bounds the burst rate to X's measured allowance (50 requests per 15 minutes).
- `api_http_impersonate` now defaults to `"chrome"`, which follows the newest Chrome fingerprint that the installed `curl_cffi` supports. Before, the engine pinned `chrome120` (a December 2023 browser), and an old TLS fingerprint next to current cookies is a mismatch that anti-bot systems weigh.
- `min_delay_s` now defaults to `1.0`: a floor between two requests of one account, so a burst does not arrive at wire speed. X counts the window total, so the floor costs little. Set `0` to remove it.
- The followers/following paths now hold their own window budget, `relationship_window_request_limit` (default 45). X allows 50 requests per window at the graph endpoint and restricts an account there more easily than at a search, so the budget keeps a margin of 5 instead of spending the full search budget.
- `search()` sorts by `"Latest"` by default. `"Top"` is a ranked selection: a measured 20,000-tweet Top order returned about 1,900 unique tweets because the ranked pages repeat. `"Latest"` is chronological and fills a volume order. Pass `display_type="Top"` for the old behavior. Note: a resume checkpoint keys on the full query including `display_type`, so a resume started under the old default does not match a run under the new default.

## [5.4.0] - 2026-09-07

### Added

- A proxy URL can now contain a `{session}` placeholder, for example `http://user,session-{session}:pass@proxy.example.com:8000`. Each account session replaces it with a unique token, so each account keeps its own exit IP on a rotating proxy. Without it, every account shares one exit IP, and when that exit IP dies, every retry reaches the same dead exit and the run loses data. With it, a session that is built again after a transport failure gets a new token and a new exit IP, so a retry recovers. A proxy without the placeholder works unchanged.

### Changed

- Rate limiting now paces to X's real window (about 50 requests per account per 15 minutes) instead of a fixed delay between requests. A short run bursts its window budget and finishes far faster, and a long run no longer exceeds the window and triggers `429`s that get accounts blocked. New config: `window_request_limit` (50) and `rate_limit_window_s` (900). `min_delay_s` now defaults to `0` (an optional floor); `requests_per_min` is deprecated.

### Fixed

- An account now hands off a margin above its rate-limit window, so a large run meets far fewer `429`s. X returns `x-rate-limit-remaining` on each page, and the count can lag, so X sometimes answers `429` one request before the header reaches zero. A `429` loses the page and forces a retry. The run now stops an account when the header falls to `rate_limit_min_remaining` (2 by default), rests it until its window resets (from `x-rate-limit-reset`), and continues its cursor on a fresh account. A measured live 20,000-tweet order lost about 10% of the data to `429`s that the margin prevents. Set `rate_limit_min_remaining=0` for the old behaviour, which hands off only when the window is fully spent.
- A large `Latest` search over a wide time range now returns far more of the data. A cursor chain of X stops at a depth limit while tweets remain in the range, and the run used to end there and report success. A measured live order of 20,000 tweets over 3 months returned about 21% before and about 90% after. The run now continues the range from the time of the oldest tweet it saw, which re-queries only the older, unfetched part. The run also splits the range into at least one interval per account, so every account does work and no account uses up its request budget on one dense interval. A `Top` search is ranked by engagement, not by time, and the top tweets of a range and of each half are mostly the same tweets, so the run does not continue a `Top` interval; use the `Latest` sort for a large volume. New config: `max_interval_depth` (100) caps the continuation as a safety backstop; the floor `scheduler_min_interval_s` and the result limit are the real bounds. Set `max_interval_depth=0` to turn the continuation off.
- `max_empty_pages` now defaults to `3` instead of `1`. X sends an empty page in the middle of a chain while results remain, so a value of `1` ended the search at the first gap and returned a small part of the data while reporting success. A fixture where empty pages fall singly between data pages collected 2 of 6 tweets at `1` and all 6 at `3`. Set it back to `1` for the old behaviour.
- An account is no longer blocked for 30 days by a routine message from X. A `401` or `403` from a page of tweets is not proof that an account is dead — X sends it for a tweet one account cannot read, while the credentials still work. The worker now confirms with a self-lookup of the account's own handle before the long block. An unconfirmed error gives a short cooldown, so a healthy account returns in minutes instead of a month. Set `pool_wait_max_s` and the cooldown fields in `ScweetConfig` to tune the behaviour.
- A run no longer fails at once when every account is on a cooldown. It waits up to `pool_wait_max_s` (120s by default) for a cooldown to expire and retries, because a cooldown expires. Set `pool_wait_max_s=0` to keep the old immediate failure.
- Account repair no longer reports success when the write fails. `_attempt_account_repair` returned `True` and logged "repair succeeded" even when the database write raised, so an operator believed the pool held a repaired account that was not there. It now returns `False` and logs a warning. A failed account release also logs a warning instead of passing silently, because a failed release drops the account from the pool with no record.

## [5.3.1] - 2026-05-19

### Fixed

- Transaction-id bootstrap failure — Twitter changed the webpack manifest format, breaking the upstream `get_ondemand_file_url` regex (`XClientTransaction` 1.0.2). Replaced with positional string extraction that survives manifest reshuffles.

---

## [5.3.0] - 2026-04-14

### Added

- **`manifest_scrape_on_init=` constructor shorthand** — pass `manifest_scrape_on_init=True` directly to `Scweet()` without needing `ScweetConfig`. Overrides the config value (same pattern as `proxy=`).
- **`--manifest-scrape-on-init` CLI flag** — scrape fresh GraphQL query IDs from X's `main.js` bundle on startup from the command line.
- **`save_name=` parameter** on `search`, `get_profile_tweets`, `get_followers`, `get_following`, and `get_user_info` — set a custom base filename for saved output (without extension).

### Changed

- Documentation now marks `ct0` as optional in cookies examples — Scweet bootstraps it automatically from `auth_token`.
- Manifest scrape docs updated to reflect the new top-level constructor arg and CLI flag.

---

## [5.2.0] - 2026-04-03

### Added

- **`proxy=` constructor shorthand** — pass a proxy URL directly to `Scweet(proxy="http://host:port")` without needing `ScweetConfig`. Overrides any proxy set in config.

### Fixed

- Python 3.9 compatibility — replaced `dict[str, Any] | str` union syntax with `Union[dict[str, Any], str]` in `ScweetConfig`. Pydantic evaluates field annotations at runtime, so the `|` syntax (PEP 604, Python 3.10+) caused a `TypeError` on 3.9.

---

## [5.1.0] - 2026-03-25

### Added

- **Command-line interface** — `scweet` command installed with the package. Subcommands: `search`, `profile-tweets`, `followers`, `following`, `user-info`. Full filter, auth, and output options. Use `--pretty` to print to stdout or `--save` to write files.
- **`embedded_text`** field — populated for quote tweets (quoted tweet text) and retweets (full retweet text), extracted from the GraphQL response.
- **`RateLimitError` / `AuthError`** — targeted exception subclasses of `RunFailed`, raised automatically based on dominant HTTP error codes (429 → `RateLimitError`, 401/403 → `AuthError`). Both exported from the top-level package.
- **Canonical CSV column order** — `TWEET_COLUMN_ORDER` / `USER_COLUMN_ORDER` constants ensure consistent, human-readable column ordering. User and media fields are flattened to `user_screen_name`, `user_name`, `image_links` in CSV; Python/JSON output preserves nested structure.
- Progress logging — human-readable start message with query/dates/limit; per-batch "Collected N / limit" updates; internal noise demoted to DEBUG.
- Output schema tables, method docstrings, troubleshooting guide, and full error hierarchy in `DOCUMENTATION.md`.

### Fixed

- `strict` removed from `ScweetConfig` — errors always raise exceptions (was silently swallowed by default).
- `--tweet-type` CLI choices corrected to `originals-only`, `replies-only`, `retweets-only`, `exclude-replies`, `exclude-retweets`.
- `--hashtag` renamed to `--hashtags-any`, `--exclude` renamed to `--exclude-words` to match library parameter names.
- Default search window extended from 7 to 30 days when `since` is omitted.
- `configure_logging` removed from public exports (still used internally by the CLI).
- `AccountPoolExhausted` message now includes account counts (total, unusable, cooling down).
- `db_path` constructor argument now always takes precedence over `ScweetConfig(db_path=...)`.
- Fixed `query=''` in runner logs (was reading wrong field from `SearchRequest`).

---

## [5.0.0] - 2025

> **Why the rewrite?** The migration from browser automation to direct GraphQL API calls began in v3. Twitter/X progressively restricted anonymous access from 2023 onwards, making the browser-based approach increasingly brittle. v5 completed the transition by removing the browser dependency entirely. Scweet now calls X's internal GraphQL API directly — the same one the web app uses — authenticated with browser cookies. The result is faster, leaner (no headless browser), and maintainable as X's API evolves.

### Added

- Simplified public API: `Scweet`, `ScweetConfig`, `ScweetDB`, `configure_logging`.
- Flat `ScweetConfig` (~35 fields, all with sensible defaults). No nested config sections.
- Structured search filters: `all_words`, `any_words`, `exact_phrases`, `from_users`, `to_users`, `mentioning_users`, `hashtags_any`, `has_images`, `has_videos`, `min_likes`, `min_replies`, `min_retweets`, geo filters, and more.
- Profile tweets: `get_profile_tweets()` / `aget_profile_tweets()`.
- Followers/following: `get_followers()` / `aget_followers()`, `get_following()` / `aget_following()` with optional `raw_json` toggle.
- User info: `get_user_info()` / `aget_user_info()`.
- Output saving: `save=True` + `save_format="csv|json|both"` on all methods.
- Resume interrupted searches: `resume=True` (SQLite cursor checkpoints).
- Auto-updating GraphQL query IDs: `ScweetConfig(manifest_scrape_on_init=True)`.
- Account management via `ScweetDB`: `accounts_summary`, `list_accounts`, `repair_account`, `reset_account_cooldowns`, `clear_leases`, `reset_daily_counters`, and more.
- SQLite-backed account pool with lease/heartbeat lifecycle, daily caps, and cooldown tracking.
- `XClientTransaction` header generation (required by X since late 2024).
- `configure_logging()` helper with `simple` and `detailed` profiles.

### Breaking (vs v4)

- Removed legacy import path `from Scweet.scweet import Scweet`.
- Removed legacy constructor args `n_splits`, `concurrency` (on constructor — use `ScweetConfig(concurrency=...)`).
- Removed legacy query input keys on `scrape`/`ascrape` (`words`, `from_account`, etc.).
- Removed `ResumeMode`, `BootstrapStrategy`, `ApiHttpMode` from public exports.
- Removed nested config sections (`pool.concurrency` -> `concurrency`, `operations.daily_requests_limit` -> `daily_requests_limit`, etc.).
- Config is now a flat `ScweetConfig` Pydantic model (no `from_sources` class method).
- Constructor is now `Scweet(cookies_file=, auth_token=, cookies=, db_path=, config=)`.
- `scrape()`/`ascrape()` replaced by `search()`/`asearch()`.
- Resume mode is `db_cursor` only (CSV-based resume removed).

### Removed

- `nodriver` dependency and browser-based login.
- `requests` HTTP fallback (v5 requires `curl_cffi`).
- Legacy CSV resume mode.
- `DOCUMENTATION.md` (was stale v4 docs; recreated for v5).
