"""With `show_sensitive_content=True`, each account turns off "Hide sensitive content" once, before its first search.

An account hides sensitive posts from its search and from the replies of a tweet. Measured 2026-11-17: with the filter
on, a search of 2 pages returned 15 posts; with it off, 40. The write changes a setting of the user's account, so it
never runs by default.
"""

from __future__ import annotations

import asyncio

from Scweet.api_engine import ApiEngine
from Scweet.models import SearchRequest, SearchResult, TweetRecord
from Scweet.runner import Runner

from test_runner import _FakeAccountsRepo, _FakeRunsRepo, _runner_config


class _Session:
    def __init__(self):
        self.posts = []

    async def post(self, url, **kwargs):
        self.posts.append((url, kwargs.get("json")))

        class _R:
            status_code = 200

        return _R()


def test_the_write_goes_to_the_search_settings_of_the_account():
    session = _Session()
    engine = ApiEngine(config={}, accounts_repo=None, manifest_provider=None, transaction_id_provider=None)
    account = {"username": "a", "cookies_json": '{"auth_token": "x", "ct0": "y", "twid": "u%3D1234567"}'}
    assert asyncio.run(engine.show_sensitive_content(account, session=session)) is True
    assert session.posts == [(
        "https://x.com/i/api/1.1/strato/column/User/1234567/search/searchSafety",
        {"optInFiltering": False, "optInBlocking": True},
    )]


class _Engine:
    def __init__(self):
        self.shown = []

    async def search_tweets(self, request):
        return {"result": SearchResult(tweets=[TweetRecord(tweet_id="t", text="ok")]), "cursor": None,
                "status_code": 200, "headers": {}}

    async def show_sensitive_content(self, account, *, session=None):
        self.shown.append(account["username"])
        return True


class _Builder:
    def build(self, account):
        return object(), {}


def _run(enabled):
    config = _runner_config(n_splits=1, concurrency=1, min_interval_s=3600)
    config.show_sensitive_content = enabled
    engine = _Engine()
    runner = Runner(config=config, repos={"accounts_repo": _FakeAccountsRepo(["acct-a"]), "runs_repo": _FakeRunsRepo()},
                    engines={"api_engine": engine, "account_session_builder": _Builder()}, outputs=None)
    request = SearchRequest(since="2026-02-01_00:00:00_UTC", until="2026-02-01_00:10:00_UTC", search_query="x")
    asyncio.run(runner.run_search(request))
    asyncio.run(runner.run_search(request))
    return engine.shown


def test_it_runs_once_for_each_account_when_turned_on():
    assert _run(True) == ["acct-a"]


def test_it_never_runs_by_default():
    assert _run(False) == []
