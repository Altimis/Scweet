"""One timeout of the proxy check does not end a run: the check tries the exit a second time.

Measured live on 2026-12-02: the check of an account's exit timed out once after 10 s, the run ended with 0 tweets,
and the next requests through that exit answered. A wrong password of the proxy (407) is not retried.
"""

from __future__ import annotations

import asyncio

from Scweet.models import SearchRequest, SearchResult, TweetRecord
from Scweet.runner import Runner

from test_runner import _FakeAccountsRepo, _FakeRunsRepo, _runner_config


class _Engine:
    async def search_tweets(self, request):
        return {"result": SearchResult(tweets=[TweetRecord(tweet_id="t", text="ok")]), "cursor": None,
                "status_code": 200, "headers": {}}


class _Builder:
    def build(self, account):
        return object(), {}


def _run(results):
    config = _runner_config(n_splits=1, concurrency=1, min_interval_s=3600)
    config.proxy_check_on_lease = True
    config.proxy = "http://user:pw@proxy.example:8000"
    runner = Runner(config=config, repos={"accounts_repo": _FakeAccountsRepo(["acct-a"]), "runs_repo": _FakeRunsRepo()},
                    engines={"api_engine": _Engine(), "account_session_builder": _Builder()}, outputs=None)
    checks = []

    async def fake_check(proxy, *, url, timeout_s):
        checks.append(1)
        return results[min(len(checks), len(results)) - 1]

    runner._proxy_smoke_check = fake_check
    request = SearchRequest(since="2026-02-01_00:00:00_UTC", until="2026-02-01_00:10:00_UTC", search_query="x")
    try:
        result = asyncio.run(runner.run_search(request))
        return result.stats.tweets_count, len(checks)
    except Exception:
        return 0, len(checks)


def test_a_check_that_times_out_once_passes_on_its_second_try():
    assert _run([(False, 599, "timeout"), (True, 200, "")]) == (1, 2)


def test_a_wrong_proxy_password_is_not_tried_again():
    assert _run([(False, 407, "proxy_auth_required"), (True, 200, "")]) == (0, 1)
