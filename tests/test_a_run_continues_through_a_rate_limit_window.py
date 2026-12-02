"""A search continues through the rate-limit window of X, and a locked account returns after its rest.

X allows 50 search requests in 15 minutes for each account (measured 2026-08-31). The runner leased its accounts once,
and a worker left its account at the rate-limit margin. With one account and a limit of 5,000, a run sent 48 requests,
returned 960 tweets, and raised nothing: the user read a short list as the complete result. Now the run leases a
replacement while work remains, and waits for the earliest account up to `run_wait_max_s`.

The fake engine below plays the window of X with a short period, so the test runs in seconds.
"""

from __future__ import annotations

import asyncio
import math
import time

from Scweet.config import ScweetConfig
from Scweet.models import SearchRequest, SearchResult, TweetRecord
from Scweet.repos import AccountsRepo
from Scweet.runner import Runner
from Scweet.storage import session_scope
from Scweet.schema import AccountTable

WINDOW_REQUESTS = 10
WINDOW_S = 1.0


class _WindowedX:
    """X with a window of WINDOW_REQUESTS requests that resets WINDOW_S after its first request."""

    def __init__(self):
        self.window_start = None
        self.used = 0
        self.requests = 0

    async def search_tweets(self, request):
        now = time.time()
        if self.window_start is None or now >= self.window_start + WINDOW_S:
            self.window_start, self.used = now, 0
        self.used += 1
        self.requests += 1
        tweets = [TweetRecord(tweet_id=str(self.requests * 100 + i), text="t") for i in range(20)]
        return {
            "result": SearchResult(tweets=tweets),
            "cursor": f"c{self.requests}",
            "continue_with_cursor": True,
            "status_code": 200,
            "headers": {
                "x-rate-limit-remaining": str(WINDOW_REQUESTS - self.used),
                "x-rate-limit-reset": str(math.ceil(self.window_start + WINDOW_S)),
            },
        }


def _config(tmp_path, **overrides):
    values = dict(
        db_path=str(tmp_path / "state.db"),
        window_request_limit=WINDOW_REQUESTS,
        rate_limit_window_s=WINDOW_S,
        min_delay_s=0.0,
        cooldown_jitter_s=0.0,
        pool_wait_poll_s=0.5,
        n_splits=1,
    )
    values.update(overrides)
    return ScweetConfig(**values)


def _runner(cfg, engine, usernames=("acct-a",)):
    repo = AccountsRepo(cfg.db_path, require_auth_material=True, daily_pages_limit=1000, daily_tweets_limit=100_000)
    for name in usernames:
        repo.upsert_account(
            {"username": name, "auth_token": "a" * 40, "csrf": "c" * 32,
             "cookies_json": {"auth_token": "a" * 40, "ct0": "c" * 32}, "status": 1}
        )
    runner = Runner(
        config=cfg,
        repos={"accounts_repo": repo},
        engines={"engine": engine, "account_session_builder": None},
        outputs={},
    )
    return runner, repo


def _search(runner, limit):
    request = SearchRequest(
        since="2026-01-01_00:00:00_UTC", until="2026-01-02_00:00:00_UTC", search_query="x", limit=limit
    )
    return asyncio.run(runner.run_search(request))


def test_one_account_reads_past_its_first_window(tmp_path):
    engine = _WindowedX()
    runner, _ = _runner(_config(tmp_path), engine)

    result = _search(runner, limit=400)

    # One window gives 8 pages (the run stops 2 requests before the limit): 160 tweets. 400 needs three windows.
    assert result.stats.tweets_count >= 400
    assert engine.requests >= 20


def test_with_no_wait_the_run_ends_at_the_first_window(tmp_path):
    engine = _WindowedX()
    runner, _ = _runner(_config(tmp_path, run_wait_max_s=0), engine)

    result = _search(runner, limit=400)

    assert result.stats.tweets_count == 160


def test_a_run_does_not_wait_for_an_account_that_returns_after_its_budget(tmp_path):
    class _LongWindow(_WindowedX):
        async def search_tweets(self, request):
            page = await super().search_tweets(request)
            page["headers"]["x-rate-limit-reset"] = str(int(time.time()) + 3600)
            return page

    runner, _ = _runner(_config(tmp_path, run_wait_max_s=60), _LongWindow())

    started = time.time()
    result = _search(runner, limit=400)

    assert result.stats.tweets_count == 160
    assert time.time() - started < 10


def test_a_locked_account_returns_after_its_rest(tmp_path):
    cfg = _config(tmp_path)
    runner, repo = _runner(cfg, _WindowedX())
    with session_scope(cfg.db_path) as session:
        account = session.query(AccountTable).one()
        account.status = 423
        account.available_til = time.time() - 1

    leased = repo.acquire_leases(1, run_id="r", worker_id_prefix="w")

    assert [a["username"] for a in leased] == ["acct-a"]


def test_a_run_without_network_fails_at_once_and_does_not_wait(tmp_path):
    """Each network failure rests the account 120 s. A wait for that account turned a fast error into six minutes."""
    import pytest

    from Scweet.exceptions import NetworkError, RunFailed

    class _NoNetwork:
        async def search_tweets(self, request):
            return {"result": SearchResult(), "cursor": None, "status_code": 599, "headers": {},
                    "text_snippet": "network down"}

    runner, _ = _runner(_config(tmp_path), _NoNetwork())

    started = time.time()
    with pytest.raises((NetworkError, RunFailed)):
        _search(runner, limit=100)
    assert time.time() - started < 10
