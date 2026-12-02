"""A suspended account rests for days, and the log names the suspension.

X still shows a suspended user its own profile, so the self-lookup said "alive", and a suspended account came back
after each short cooldown to fail its next search. verify_credentials answers `"suspended": true` (captured
2026-11-21, `fixtures/verify_credentials_suspended_real.json`).
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from Scweet.api_engine import ApiEngine
from Scweet.http_utils import SEARCH_REFUSED_STATUS
from Scweet.models import SearchRequest, SearchResult, TweetRecord
from Scweet.runner import Runner

from test_runner import _FakeAccountsRepo, _FakeRunsRepo, _runner_config

SUSPENDED = json.loads((Path(__file__).parent / "fixtures" / "verify_credentials_suspended_real.json").read_text())


class _Session:
    proxies, cookies, headers = {}, {}, {}

    def __init__(self, payload):
        self.payload = payload
        self.urls = []

    async def get(self, url, **kwargs):
        self.urls.append(url)
        payload = self.payload

        class _R:
            status_code, headers, text = 200, {}, json.dumps(payload)

            def json(self):
                return payload

        return _R()


def _state(payload):
    session = _Session(payload)
    engine = ApiEngine(config={}, accounts_repo=None, manifest_provider=None,
                       session_factory=lambda: session, transaction_id_provider=None)
    return asyncio.run(engine.account_state({"username": "a"}, session=session)), session


def test_verify_credentials_names_a_suspension():
    state, session = _state(SUSPENDED)
    assert state == "suspended"
    assert session.urls[0].startswith("https://api.x.com/1.1/account/verify_credentials.json")


def test_an_active_account_and_an_unknown_answer():
    assert _state(dict(SUSPENDED, suspended=False))[0] == "active"
    assert _state({"errors": [{"code": 34}]})[0] is None


class _RefusedThenServes:
    def __init__(self):
        self.first_status = SEARCH_REFUSED_STATUS
        self.calls = 0
        self.checked = []

    async def search_tweets(self, request):
        self.calls += 1
        if self.calls == 1:
            return {"result": SearchResult(), "cursor": None, "status_code": self.first_status, "headers": {}}
        return {"result": SearchResult(tweets=[TweetRecord(tweet_id="t", text="ok")]), "cursor": None,
                "status_code": 200, "headers": {}}

    async def account_state(self, account, *, session=None):
        self.checked.append(account["username"])
        return "suspended"


class _Builder:
    def build(self, account):
        return object(), {}


import pytest


@pytest.mark.parametrize("first_status", [SEARCH_REFUSED_STATUS, 404])
def test_a_refused_account_that_x_suspended_rests_for_days(first_status):
    """Measured live on 2026-12-02: X answered the search of a suspended account with 404 and an empty body."""
    accounts = _FakeAccountsRepo(["acct-a", "acct-b"])
    engine = _RefusedThenServes()
    engine.first_status = first_status
    runner = Runner(
        config=_runner_config(n_splits=1, concurrency=1, min_interval_s=3600),
        repos={"accounts_repo": accounts, "runs_repo": _FakeRunsRepo()},
        engines={"api_engine": engine, "account_session_builder": _Builder()},
        outputs=None,
    )
    request = SearchRequest(since="2026-02-01_00:00:00_UTC", until="2026-02-01_00:10:00_UTC", search_query="x")
    result = asyncio.run(runner.run_search(request))

    assert result.stats.tweets_count == 1
    assert engine.checked == ["acct-a"]
    first = accounts.release_calls[0]["fields_to_set"]
    assert first["cooldown_reason"] == "suspended"
    assert first["available_til"] > time.time() + 6 * 24 * 3600
