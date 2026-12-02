"""A refused search, a signed 404 and a lock move the interval to another account.

X refuses the search of an account with HTTP 200: an error "Internal server error" on the path of the timeline, and an
empty `search_timeline` (captured 2026-11-21, `fixtures/search_refused_real.json`). The engine read that answer as an
empty page, so the run ended the interval as "no more tweets" and the account kept its status.

A 404 with a valid transaction id and the lock (423) failed the interval at once, with 0 retries, also when a second
account was free. Each of these statuses names the account or its request, not the interval.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from Scweet.api_engine import ApiEngine
from Scweet.config import ScweetConfig
from Scweet.cooldown import compute_cooldown
from Scweet.http_utils import SEARCH_REFUSED_STATUS
from Scweet.models import SearchRequest, SearchResult, TweetRecord
from Scweet.runner import Runner

from test_runner import _FakeAccountsRepo, _FakeRunsRepo, _runner_config

FIXTURES = Path(__file__).parent / "fixtures"
REFUSED = json.loads((FIXTURES / "search_refused_real.json").read_text(encoding="utf-8"))


class _Response:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload
        self.headers = {}
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class _Session:
    def __init__(self, payload):
        self.proxies, self.cookies, self.headers = {}, {}, {}
        self._payload = payload

    async def get(self, url, **kwargs):
        return _Response(self._payload)

    async def close(self):
        pass


class _Provider:
    enabled = True

    def generate(self, *, method: str, path: str):
        return "txid"

    def refresh(self):
        return True


def _get(payload):
    session = _Session(payload)
    engine = ApiEngine(
        config={}, accounts_repo=None, manifest_provider=None,
        session_factory=lambda: session, transaction_id_provider=_Provider(),
    )
    return asyncio.run(engine._graphql_get(
        url="https://x.com/i/api/graphql/x/SearchTimeline", params={}, timeout_s=5, session=session,
        account_context={"id": 1, "username": "alice"},
    ))


class TestTheEngineNamesTheRefusal:
    def test_the_captured_refusal_maps_to_its_status(self):
        data, status, _headers, _snippet = _get(REFUSED)
        assert data is None
        assert status == SEARCH_REFUSED_STATUS

    def test_an_error_with_a_timeline_is_not_a_refusal(self):
        payload = json.loads(json.dumps(REFUSED))
        payload["data"]["search_by_raw_query"]["search_timeline"] = {"timeline": {"instructions": []}}
        assert ApiEngine._is_refused_search(payload) is False

    def test_an_error_of_another_operation_is_not_a_refusal_of_search(self):
        payload = json.loads(json.dumps(REFUSED))
        payload["errors"][0]["path"] = ["user", "result", "timeline"]
        assert ApiEngine._is_refused_search(payload) is False

    def test_the_account_rests_and_keeps_a_reusable_status(self):
        config = ScweetConfig(cooldown_jitter_s=0)
        status, until_ts, reason = compute_cooldown(SEARCH_REFUSED_STATUS, {}, config)
        assert (status, reason) == (1, "search_refused")
        assert until_ts > 5 * 3600 + __import__("time").time()


class _FirstPageFails:
    """The first request answers `status`; every later request serves one tweet."""

    def __init__(self, status):
        self.status = status
        self.calls = 0

    async def search_tweets(self, request):
        self.calls += 1
        if self.calls == 1:
            return {"result": SearchResult(), "cursor": None, "status_code": self.status, "headers": {}}
        return {
            "result": SearchResult(tweets=[TweetRecord(tweet_id=f"t{self.calls}", text="ok")]),
            "cursor": None, "status_code": 200, "headers": {},
        }


def _run_two_accounts(status):
    accounts = _FakeAccountsRepo(["acct-a", "acct-b"])
    runner = Runner(
        config=_runner_config(n_splits=1, concurrency=1, min_interval_s=3600),
        repos={"accounts_repo": accounts, "runs_repo": _FakeRunsRepo()},
        engines={"api_engine": _FirstPageFails(status)},
        outputs=None,
    )
    request = SearchRequest(
        since="2026-02-01_00:00:00_UTC", until="2026-02-01_00:10:00_UTC", search_query="x", limit=10
    )
    return asyncio.run(runner.run_search(request)), accounts


class TestTheIntervalMovesToAnotherAccount:
    def _check(self, status):
        result, accounts = _run_two_accounts(status)
        assert result.stats.tweets_count == 1, f"the interval of a {status} was lost"
        assert result.stats.tasks_failed == 0
        assert result.stats.retries == 1
        assert [c["lease_id"] for c in accounts.release_calls][:1] == ["lease-1"]

    def test_a_refused_search(self):
        self._check(SEARCH_REFUSED_STATUS)

    def test_a_signed_404(self):
        self._check(404)

    def test_a_lock(self):
        self._check(423)
