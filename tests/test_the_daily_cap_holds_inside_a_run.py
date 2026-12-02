"""The daily cap of an account holds inside a run, and another account continues the work.

The lease checked `daily_requests_limit` only when it took an account. A follower list of a large profile kept one
account for hours: proven offline on 2026-12-01, 400 requests on one lease against a cap of 300.
"""

from __future__ import annotations

import asyncio
import time

import Scweet.api_engine as api_engine_mod
from Scweet.api_engine import ApiEngine
from Scweet.config import ScweetConfig
from Scweet.manifest import ManifestProvider
from Scweet.models import ProfileTimelineRequest, SearchRequest, SearchResult, TweetRecord
from Scweet.repos import AccountsRepo
from Scweet.runner import Runner
from Scweet.schema import AccountTable
from Scweet.storage import session_scope

CAP = 3


def _repo(db):
    repo = AccountsRepo(db, require_auth_material=True, daily_pages_limit=CAP, daily_tweets_limit=100_000)
    for name in ("first", "second"):
        repo.upsert_account({"username": name, "auth_token": name * 8, "csrf": "c" * 32,
                             "cookies_json": {"auth_token": name * 8, "ct0": "c" * 32}, "status": 1})
    return repo


def _daily(db):
    with session_scope(db) as session:
        return {a.username: a.daily_requests or 0 for a in session.query(AccountTable).all()}


def test_a_search_hands_its_interval_over_at_the_daily_cap(tmp_path):
    db = str(tmp_path / "state.db")
    repo = _repo(db)

    class _Endless:
        calls = 0

        async def search_tweets(self, request):
            _Endless.calls += 1
            tweets = [TweetRecord(tweet_id=f"{_Endless.calls}-{i}", text="t") for i in range(20)]
            return {"result": SearchResult(tweets=tweets), "cursor": f"c{_Endless.calls}", "continue_with_cursor": True,
                    "status_code": 200, "headers": {}}

    cfg = ScweetConfig(db_path=db, min_delay_s=0.0, n_splits=1, concurrency=1, cooldown_jitter_s=0.0)
    runner = Runner(config=cfg, repos={"accounts_repo": repo}, engines={"engine": _Endless(),
                    "account_session_builder": None}, outputs={})
    request = SearchRequest(since="2026-01-01_00:00:00_UTC", until="2026-01-02_00:00:00_UTC", search_query="x",
                            limit=1000)
    result = asyncio.run(runner.run_search(request))

    assert _daily(db) == {"first": CAP, "second": CAP}
    assert result.stats.tweets_count == 2 * CAP * 20


def test_a_profile_timeline_hands_its_cursor_over_at_the_daily_cap(tmp_path, monkeypatch):
    class _Builder:
        def __init__(self, **kwargs):
            pass

        def build(self, account):
            return object(), {}

        def close(self, session):
            return None

    monkeypatch.setattr(api_engine_mod, "AccountSessionBuilder", _Builder)
    db = str(tmp_path / "state.db")
    repo = _repo(db)
    engine = ApiEngine(config=ScweetConfig(db_path=db, min_delay_s=0.0, cooldown_jitter_s=0.0), accounts_repo=repo,
                       manifest_provider=ManifestProvider(db, None, 3600))
    pages = []

    async def fake_get(*, url, params, timeout_s, session, account_context, **kwargs):
        if "UserByScreenName" in url:
            return {"data": {"user": {"result": {"rest_id": "1", "__typename": "User"}}}}, 200, {}, ""
        pages.append(account_context.get("username"))
        return {"page": len(pages)}, 200, {"x-rate-limit-remaining": "100"}, ""

    engine._graphql_get = fake_get
    engine._extract_user_result = lambda data: {"rest_id": "1"}
    engine._extract_profile_tweets_and_cursor = lambda data: (
        [TweetRecord(tweet_id=f"{data['page']}-{i}", text="t") for i in range(20)], f"c{data['page']}"
    )
    request = ProfileTimelineRequest(targets=[{"username": "nasa", "raw": "nasa"}], cursor_handoff=True, limit=200)
    asyncio.run(engine.get_profile_tweets(request))

    assert pages.count("first") <= CAP and pages.count("second") >= 1
