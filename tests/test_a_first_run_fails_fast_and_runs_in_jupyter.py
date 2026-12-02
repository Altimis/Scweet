"""A sync method works where an event loop already runs, and a pool with no usable account fails at once.

1. Every sync method called `asyncio.run`, which refuses to start inside a running loop. In Jupyter, `s.search(...)`
   raised "asyncio.run() cannot be called from a running event loop".
2. With no usable account at all, a run waited `pool_wait_max_s` (120 s) for a cooldown that could never end, and a
   new user with a rejected token waited two minutes for the error.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from Scweet import Scweet, ScweetConfig
from Scweet.exceptions import AccountPoolExhausted
from Scweet.models import SearchResult, TweetRecord


class _Runner:
    async def run_search(self, request, on_tweets_batch=None, *, keep_tweets=True):
        return SearchResult(tweets=[TweetRecord(tweet_id="1", text="t")])


def test_a_sync_method_works_inside_a_running_event_loop(tmp_path):
    client = Scweet(db_path=str(tmp_path / "state.db"), config=ScweetConfig(save_dir=str(tmp_path)), provision=False)
    client._runner = _Runner()

    async def notebook_cell():
        return client.search("x", since="2026-02-01", until="2026-02-02")

    rows = asyncio.run(notebook_cell())
    assert [r["tweet_id"] for r in rows] == ["1"]


def test_a_pool_with_no_usable_account_fails_at_once(tmp_path):
    client = Scweet(db_path=str(tmp_path / "state.db"), provision=False)

    started = time.time()
    with pytest.raises(AccountPoolExhausted):
        client.search("x", since="2026-02-01", until="2026-02-02")
    assert time.time() - started < 10
