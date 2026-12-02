"""The user-info and timeline paths stop an account at the window of X, and the account rests.

Proven offline on 2026-12-01: with 100 handles and one account that X answered 429 after 3 lookups, the user-info path
sent all 100 requests, 97 of them after the first 429, at full speed, and released the account with no cooldown. The
timeline path had no limiter, and released an account that X answered 429 with no cooldown, so the next target leased
the same account at once.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

import Scweet.api_engine as api_engine_mod
from Scweet.api_engine import ApiEngine
from Scweet.config import ScweetConfig
from Scweet.manifest import ManifestProvider
from Scweet.models import ProfileRequest, ProfileTimelineRequest
from Scweet.repos import AccountsRepo
from Scweet.schema import AccountTable
from Scweet.storage import session_scope

USER = json.loads((Path(__file__).parent / "fixtures" / "user_info_elonmusk.json").read_text(encoding="utf-8"))
LOOKUP_OK = {"data": {"user": {"result": USER.get("raw") or USER}}}


class _Builder:
    def __init__(self, **kwargs):
        pass

    def build(self, account):
        return object(), {}

    def close(self, session):
        return None


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    monkeypatch.setattr(api_engine_mod, "AccountSessionBuilder", _Builder)
    db = str(tmp_path / "state.db")
    cfg = ScweetConfig(db_path=db, min_delay_s=0.0, cooldown_jitter_s=0.0)
    repo = AccountsRepo(db, require_auth_material=True)
    repo.upsert_account({"username": "only", "auth_token": "a" * 40, "csrf": "c" * 32,
                         "cookies_json": {"auth_token": "a" * 40, "ct0": "c" * 32}, "status": 1})
    return ApiEngine(config=cfg, accounts_repo=repo, manifest_provider=ManifestProvider(db, None, 3600)), db


def _account(db):
    with session_scope(db) as session:
        row = session.query(AccountTable).one()
        return {"available_til": row.available_til or 0.0, "daily_requests": row.daily_requests,
                "cooldown_reason": row.cooldown_reason}


def test_user_info_stops_the_account_at_its_first_429(engine):
    eng, db = engine
    calls = []

    async def fake_get(**kwargs):
        calls.append(1)
        if len(calls) <= 3:
            return LOOKUP_OK, 200, {}, ""
        return None, 429, {"x-rate-limit-remaining": "0", "x-rate-limit-reset": str(int(time.time()) + 900)}, ""

    eng._graphql_get = fake_get
    handles = [f"user{i}" for i in range(100)]
    out = asyncio.run(eng.get_profiles(ProfileRequest(targets=[{"username": h, "raw": h} for h in handles])))

    assert len(calls) == 4, "after the 429, no other handle may go to X from that account"
    assert len(out["items"]) == 3
    account = _account(db)
    assert account["available_til"] > time.time() + 800
    assert account["daily_requests"] == 4


def test_a_timeline_rests_the_account_that_x_refused(engine):
    eng, db = engine
    log = []

    async def fake_get(*, url, params, timeout_s, session, account_context, **kwargs):
        log.append("lookup" if "UserByScreenName" in url else "timeline")
        if "UserByScreenName" in url:
            return LOOKUP_OK, 200, {}, ""
        return None, 429, {"x-rate-limit-remaining": "0", "x-rate-limit-reset": str(int(time.time()) + 900)}, ""

    eng._graphql_get = fake_get
    targets = [{"username": f"user{i}", "raw": f"user{i}"} for i in range(5)]
    out = asyncio.run(eng.get_profile_tweets(ProfileTimelineRequest(targets=targets)))

    assert log.count("timeline") == 1, "the next targets leased the account that X had just refused"
    assert out["completed"] is False
    assert _account(db)["available_til"] > time.time() + 800


def test_a_profile_continues_on_another_account_when_x_stops_the_first(tmp_path, monkeypatch):
    """The move of the cursor to another account was off by default, so the profile ended partial with no error."""
    monkeypatch.setattr(api_engine_mod, "AccountSessionBuilder", _Builder)
    db = str(tmp_path / "state.db")
    repo = AccountsRepo(db, require_auth_material=True)
    for name in ("first", "second"):
        repo.upsert_account({"username": name, "auth_token": name * 8, "csrf": "c" * 32,
                             "cookies_json": {"auth_token": name * 8, "ct0": "c" * 32}, "status": 1})
    eng = ApiEngine(config=ScweetConfig(db_path=db, min_delay_s=0.0, cooldown_jitter_s=0.0), accounts_repo=repo,
                    manifest_provider=ManifestProvider(db, None, 3600))
    pages = []

    async def fake_get(*, url, params, timeout_s, session, account_context, **kwargs):
        if "UserByScreenName" in url:
            return LOOKUP_OK, 200, {}, ""
        pages.append(account_context.get("username"))
        if len(pages) == 2:
            return None, 429, {"x-rate-limit-remaining": "0", "x-rate-limit-reset": str(int(time.time()) + 900)}, ""
        return {"page": len(pages)}, 200, {"x-rate-limit-remaining": "100"}, ""

    def extract(data):
        n = data["page"]
        from Scweet.models import TweetRecord
        return [TweetRecord(tweet_id=f"{n}-{i}", text="t") for i in range(20)], (f"c{n}" if n < 4 else None)

    eng._graphql_get = fake_get
    eng._extract_profile_tweets_and_cursor = extract

    from Scweet import Scweet
    client = Scweet(db_path=db, config=ScweetConfig(db_path=db), provision=False)
    request = client._profile_timeline_request(["nasa"], "profile_timeline", limit=None, max_empty_pages=None,
                                               resume=False)
    out = asyncio.run(eng.get_profile_tweets(request))

    assert len(set(pages)) == 2, "the profile must continue on the second account"
    assert len(out["result"].tweets) == 60
