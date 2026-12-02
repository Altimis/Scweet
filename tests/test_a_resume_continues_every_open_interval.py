"""A resume continues every interval that the interrupted run left open, and only those.

Before: one checkpoint for the whole query, and each interval wrote over it. A resume continued the interval that
wrote last, lost the progress of the others, and never planned the first intervals again. The checkpoint was written
only when the first run already had `resume=True`, its key ignored the structured filters (`from_users=["alice"]` and
`["bob"]` shared one checkpoint), and the default dates of the day entered the key. `get_profile_tweets` and
`get_followers` accepted `resume` and ignored it.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date

import pytest

import Scweet.client as client_mod
from Scweet import Scweet, ScweetConfig
from Scweet.models import SearchRequest, SearchResult, TweetRecord
from Scweet.repos import AccountsRepo, ResumeRepo
from Scweet.runner import Runner


def _runner(db, engine):
    accounts = AccountsRepo(db, require_auth_material=True)
    accounts.upsert_account({"username": "acct", "auth_token": "a" * 40, "csrf": "c" * 32,
                             "cookies_json": {"auth_token": "a" * 40, "ct0": "c" * 32}, "status": 1})
    cfg = ScweetConfig(db_path=db, n_splits=3, concurrency=1, min_delay_s=0.0, scheduler_min_interval_s=60)
    return Runner(config=cfg, repos={"accounts_repo": accounts, "resume_repo": ResumeRepo(db)},
                  engines={"engine": engine, "account_session_builder": None}, outputs={})


def _request(resume):
    return SearchRequest(since="2026-02-01_00:00:00_UTC", until="2026-02-01_03:00:00_UTC", search_query="x",
                         resume=resume, query_hash="the-search")


def test_an_interrupted_search_resumes_its_open_intervals_from_their_cursors(tmp_path):
    db = str(tmp_path / "state.db")
    calls = []

    class _FirstRun:
        async def search_tweets(self, request):
            calls.append((request["since"], request.get("cursor")))
            if len(calls) == 1:
                return {"result": SearchResult(tweets=[TweetRecord(tweet_id="a", text="t")]), "cursor": None,
                        "status_code": 200, "headers": {}}
            if len(calls) == 2:
                return {"result": SearchResult(tweets=[TweetRecord(tweet_id="b", text="t")]), "cursor": "next-of-2",
                        "continue_with_cursor": True, "status_code": 200, "headers": {}}
            await asyncio.sleep(30)  # the third page never arrives: Ctrl+C or a timeout

    async def interrupted():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(_runner(db, _FirstRun()).run_search(_request(resume=False)), timeout=2)

    asyncio.run(interrupted())
    first_interval, second_interval, third_interval = calls[0][0], calls[1][0], calls[2][0]

    resumed_calls = []

    class _SecondRun:
        async def search_tweets(self, request):
            resumed_calls.append((request["since"], request.get("cursor")))
            return {"result": SearchResult(tweets=[TweetRecord(tweet_id=f"r{len(resumed_calls)}", text="t")]),
                    "cursor": None, "status_code": 200, "headers": {}}

    asyncio.run(_runner(db, _SecondRun()).run_search(_request(resume=True)))

    assert sorted(resumed_calls) == sorted([(second_interval, "next-of-2"), (third_interval, None)])
    assert first_interval not in {since for since, _ in resumed_calls}
    assert ResumeRepo(db).get_checkpoint("the-search") is None, "a finished run deletes its checkpoint"


def _hash(client, **kwargs):
    request, _since, _until = client._search_request(
        "bitcoin", since=None, until=None, lang=None, display_type="Latest", limit=None, max_empty_pages=None,
        resume=False, **kwargs
    )
    return request.query_hash


def test_the_key_of_a_checkpoint_holds_the_filters_and_not_the_day(tmp_path, monkeypatch):
    client = Scweet(db_path=str(tmp_path / "state.db"), provision=False)
    assert _hash(client, from_users=["alice"]) != _hash(client, from_users=["bob"])
    assert _hash(client, from_users=["bob"]) != _hash(client, from_users=["bob"], min_likes=1000)

    today = _hash(client, from_users=["bob"])

    class _Tomorrow(date):
        @classmethod
        def today(cls):
            return date(2030, 1, 2)

    monkeypatch.setattr(client_mod, "date", _Tomorrow)
    assert _hash(client, from_users=["bob"]) == today


class _ProfileRunner:
    def __init__(self, cursors):
        self.cursors = cursors
        self.requests = []

    async def run_profile_tweets(self, request, on_tweets_page=None, *, keep_tweets=True):
        self.requests.append(request)
        return {"result": SearchResult(tweets=[TweetRecord(tweet_id="1", text="t")]),
                "resume_cursors": dict(self.cursors), "status_code": 200}


def test_a_profile_resumes_from_the_cursor_of_its_interrupted_run(tmp_path):
    client = Scweet(db_path=str(tmp_path / "state.db"), config=ScweetConfig(save_dir=str(tmp_path)), provision=False)
    client._runner = _ProfileRunner({"nasa": "cursor-at-page-7"})
    client.get_profile_tweets(["nasa"])

    client._runner = _ProfileRunner({})
    client.get_profile_tweets(["nasa"], resume=True)
    assert client._runner.requests[0].initial_cursors == {"nasa": "cursor-at-page-7"}

    client._runner = _ProfileRunner({})
    client.get_profile_tweets(["nasa"], resume=True)
    assert client._runner.requests[0].initial_cursors == {}, "a finished run deletes the cursors"
