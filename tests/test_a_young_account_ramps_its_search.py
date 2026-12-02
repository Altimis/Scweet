"""With `young_account_ramp=True`, an account that Scweet uses for the first time searches at the stage of its age.

A new X session that searches in bursts on its first day risks a suspension, and the bucket of the window let a new
account send 48 requests at once. The stages are starting values and not a measurement, so the ramp is off by
default. The age counts from the first lease by Scweet.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time

from Scweet.config import ScweetConfig
from Scweet.models import SearchRequest, SearchResult, TweetRecord
from Scweet.repos import AccountsRepo
from Scweet.runner import Runner
from Scweet.schema import AccountTable
from Scweet.storage import init_db, session_scope


class _Endless:
    def __init__(self):
        self.requests = []

    async def search_tweets(self, request):
        self.requests.append(request["_leased_account"]["username"])
        n = len(self.requests)
        tweets = [TweetRecord(tweet_id=f"{n}-{i}", text="t") for i in range(20)]
        return {"result": SearchResult(tweets=tweets), "cursor": f"c{n}", "continue_with_cursor": True,
                "status_code": 200, "headers": {"x-rate-limit-remaining": "40",
                                                "x-rate-limit-reset": str(int(time.time()) + 900)}}


def _run(tmp_path, *, ramp, stages, ages_h=(1,), limit=200):
    db = str(tmp_path / "state.db")
    repo = AccountsRepo(db, require_auth_material=True)
    for i, age_h in enumerate(ages_h):
        name = f"acct{i}"
        repo.upsert_account({"username": name, "auth_token": name * 10, "csrf": "c" * 32,
                             "cookies_json": {"auth_token": name * 10, "ct0": "c" * 32}, "status": 1})
        with session_scope(db) as session:
            row = session.query(AccountTable).filter_by(username=name).one()
            row.first_used_at = time.time() - age_h * 3600
    cfg = ScweetConfig(db_path=db, n_splits=1, concurrency=1, min_delay_s=0.0, run_wait_max_s=0,
                       young_account_ramp=ramp, young_account_ramp_stages=stages)
    engine = _Endless()
    runner = Runner(config=cfg, repos={"accounts_repo": repo}, engines={"engine": engine,
                    "account_session_builder": None}, outputs={})
    request = SearchRequest(since="2026-01-01_00:00:00_UTC", until="2026-01-02_00:00:00_UTC", search_query="x",
                            limit=limit)
    asyncio.run(runner.run_search(request))
    return engine.requests, db


def test_a_young_account_sends_only_its_share_of_the_window(tmp_path):
    requests, _db = _run(tmp_path, ramp=True, stages=[(24, 20, 0.10, 0.0)])
    assert len(requests) == 5, "a share of 0.10 of a window of 50 is 5 requests"


def test_a_young_account_stops_at_the_pages_of_its_day_and_rests_until_the_next_day(tmp_path):
    requests, db = _run(tmp_path, ramp=True, stages=[(24, 3, 1.0, 0.0)], ages_h=(1, 1))
    assert requests.count("acct0") == 3 and requests.count("acct1") == 3
    with session_scope(db) as session:
        rests = [a.available_til or 0 for a in session.query(AccountTable).all()]
    assert all(rest - time.time() > 0 for rest in rests)
    assert all(time.gmtime(rest).tm_hour == 0 and time.gmtime(rest).tm_min == 0 for rest in rests)


def test_an_account_past_its_last_stage_and_a_ramp_that_is_off_change_nothing(tmp_path):
    old, _ = _run(tmp_path / "old", ramp=True, stages=[(24, 20, 0.10, 0.0)], ages_h=(400,))
    off, _ = _run(tmp_path / "off", ramp=False, stages=[(24, 20, 0.10, 0.0)])
    assert len(old) == 10 and len(off) == 10, "200 tweets are 10 pages with no ramp"


def test_an_older_state_file_gets_the_column_of_the_first_use(tmp_path):
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, username TEXT UNIQUE, status INTEGER)")
    init_db(str(db))
    with sqlite3.connect(db) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(accounts)")}
    assert {"proxy_json", "first_used_at"} <= columns
