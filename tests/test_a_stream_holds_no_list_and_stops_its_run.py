"""A streamed run yields each row as its page arrives, holds no list of its rows, and stops when its consumer stops.

Before the iter_* methods, every method returned one list at the end of the run. A run of 100,000 tweets held every
tweet, with its raw payload, in memory until it ended, and a crash lost all of them. A stream holds at most
`stream_buffer_pages` pages. A consumer that stops early must also stop the run: otherwise the accounts continue to
send requests for rows that nobody reads, and X counts each of those requests against the account.
"""

from __future__ import annotations

import asyncio
import csv
import gc
import tracemalloc

import pytest

from Scweet import Scweet, ScweetConfig
from Scweet.models import SearchRequest, SearchResult, TweetRecord
from Scweet.runner import Runner
from Scweet.streaming import iterate_in_thread, stream_pages

from test_runner import _FakeAccountsRepo, _FakeRunsRepo, _runner_config


# ── The runner ─────────────────────────────────────────────────────────


class _EndlessEngine:
    """A search that always has a next page of 20 new tweets, each with a payload of about 2 KB."""

    def __init__(self):
        self.pages = 0

    async def search_tweets(self, request):
        self.pages += 1
        base = self.pages * 100
        tweets = [TweetRecord(tweet_id=str(base + i), text="x" * 2000) for i in range(20)]
        return {
            "result": SearchResult(tweets=tweets),
            "cursor": f"cursor-{self.pages}",
            "continue_with_cursor": True,
            "status_code": 200,
            "headers": {},
        }


def _runner(engine):
    accounts = _FakeAccountsRepo(["acct-a"])
    config = _runner_config()
    # The fake answers at once; the window of X would hold the run to 50 pages in 15 minutes.
    config.window_request_limit = 10_000
    return Runner(
        config=config,
        repos={"accounts_repo": accounts, "runs_repo": _FakeRunsRepo()},
        engines={"api_engine": engine},
        outputs=None,
    ), accounts


def _request(limit):
    return SearchRequest(
        since="2026-02-01_00:00:00_UTC", until="2026-02-01_00:20:00_UTC", search_query="bitcoin", limit=limit
    )


def test_a_streamed_search_counts_its_tweets_and_holds_none():
    received = []

    async def on_page(tweets):
        received.extend(t.tweet_id for t in tweets)

    runner, accounts = _runner(_EndlessEngine())
    result = asyncio.run(runner.run_search(_request(100), on_tweets_batch=on_page, keep_tweets=False))

    assert result.tweets == []
    assert result.stats.tweets_count == len(received) == 100
    assert len(set(received)) == 100
    assert len(accounts.release_calls) == 1


def test_a_streamed_search_keeps_its_memory_flat():
    def peak_of(keep_tweets):
        runner, _ = _runner(_EndlessEngine())

        async def on_page(tweets):
            return None

        gc.collect()
        tracemalloc.start()
        result = asyncio.run(runner.run_search(_request(4000), on_tweets_batch=on_page, keep_tweets=keep_tweets))
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        del result
        return peak

    listed, streamed = peak_of(True), peak_of(False)
    # 4,000 tweets of about 2 KB each: the list holds about 8 MB; the stream holds only the ids for the dedup.
    assert listed > 8_000_000
    assert streamed < listed / 4


# ── The async stream ───────────────────────────────────────────────────


def test_the_rows_arrive_in_order_and_an_error_of_the_run_comes_after_them():
    async def start_run(on_page):
        await on_page([1, 2])
        await on_page([3])
        raise RuntimeError("X refused the last page")

    async def consume():
        got = []
        with pytest.raises(RuntimeError, match="refused"):
            async for row in stream_pages(start_run, lambda r: r * 10, buffer_pages=1):
                got.append(row)
        return got

    assert asyncio.run(consume()) == [10, 20, 30]


def test_a_consumer_that_stops_early_stops_the_run_and_waits_for_its_release():
    state = {"pages": 0, "released": False}

    async def start_run(on_page):
        try:
            while True:
                state["pages"] += 1
                await on_page([state["pages"]])
        finally:
            await asyncio.sleep(0)  # a release of the accounts takes an await
            state["released"] = True

    async def consume():
        stream = stream_pages(start_run, lambda r: r, buffer_pages=2)
        taken = []
        async for row in stream:
            taken.append(row)
            if len(taken) == 3:
                break
        await stream.aclose()
        # Read it inside the loop: at its end, asyncio.run cancels every task left, and hides a run that kept going.
        return taken, state["released"]

    taken, released_when_the_stream_closed = asyncio.run(consume())
    assert taken == [1, 2, 3]
    assert released_when_the_stream_closed is True
    # The run waits on a full buffer, so it went at most the buffer and one page past the consumer.
    assert state["pages"] <= 3 + 2 + 1


def test_a_slow_consumer_holds_the_run_back():
    state = {"pages": 0}

    async def start_run(on_page):
        for page in range(1, 50):
            state["pages"] = page
            await on_page([page])

    async def consume():
        stream = stream_pages(start_run, lambda r: r, buffer_pages=2)
        first = await stream.__anext__()
        await asyncio.sleep(0.2)  # the consumer is busy; the run may only fill the buffer
        pages_while_busy = state["pages"]
        await stream.aclose()
        return first, pages_while_busy

    first, pages_while_busy = asyncio.run(consume())
    assert first == 1
    assert pages_while_busy <= 1 + 2 + 1


# ── The plain generator ────────────────────────────────────────────────


def _endless(state):
    async def start_run(on_page):
        try:
            while True:
                state["pages"] += 1
                await on_page([state["pages"]])
        finally:
            await asyncio.sleep(0)
            state["released"] = True

    return lambda: stream_pages(start_run, lambda r: r, buffer_pages=2)


def test_a_break_stops_the_run_before_the_loop_ends():
    state = {"pages": 0, "released": False}
    taken = []
    for row in iterate_in_thread(_endless(state), buffer_rows=4):
        taken.append(row)
        if len(taken) == 5:
            break
    assert taken == [1, 2, 3, 4, 5]
    assert state["released"] is True


def test_a_run_that_waits_for_a_page_still_stops_when_the_consumer_leaves():
    state = {"released": False}

    async def start_run(on_page):
        await on_page([1])
        try:
            await asyncio.sleep(3600)  # every account rests; the run waits for a cooldown
        finally:
            state["released"] = True

    rows = iterate_in_thread(lambda: stream_pages(start_run, lambda r: r, buffer_pages=1), buffer_rows=1)
    assert next(rows) == 1
    rows.close()
    assert state["released"] is True


def test_the_error_of_the_run_reaches_the_plain_loop():
    async def start_run(on_page):
        await on_page(["a"])
        raise ValueError("no account is usable")

    rows = []
    with pytest.raises(ValueError, match="no account"):
        for row in iterate_in_thread(lambda: stream_pages(start_run, lambda r: r, buffer_pages=1), buffer_rows=1):
            rows.append(row)
    assert rows == ["a"]


def test_the_plain_generator_works_inside_a_running_event_loop():
    """The case of Jupyter: `asyncio.run` refuses to start there, and a plain loop over a stream must not."""

    async def start_run(on_page):
        await on_page([1, 2, 3])

    async def notebook_cell():
        return list(iterate_in_thread(lambda: stream_pages(start_run, lambda r: r, buffer_pages=1), buffer_rows=2))

    assert asyncio.run(notebook_cell()) == [1, 2, 3]


# ── The client ─────────────────────────────────────────────────────────


class _PagedRunner:
    """Delivers three pages of two tweets through the page callback, as Runner.run_search does."""

    def __init__(self):
        self.keep_tweets = None
        self.pages_sent = 0

    async def run_search(self, request, on_tweets_batch=None, *, keep_tweets=True):
        self.keep_tweets = keep_tweets
        for page in range(3):
            self.pages_sent += 1
            await on_tweets_batch([
                TweetRecord(tweet_id=f"{page}-{i}", text="t", user={"screen_name": "a", "name": "A"})
                for i in range(2)
            ])
        return SearchResult(tweets=[])


def _client(tmp_path):
    cfg = ScweetConfig(save_dir=str(tmp_path), save_format="csv")
    client = Scweet(db_path=str(tmp_path / "state.db"), config=cfg, provision=False)
    client._runner = _PagedRunner()
    return client


def test_iter_search_yields_the_rows_of_search_and_asks_the_runner_to_hold_none(tmp_path):
    client = _client(tmp_path)
    rows = list(client.iter_search("bitcoin", since="2026-02-01", until="2026-02-02"))
    assert [r["tweet_id"] for r in rows] == ["0-0", "0-1", "1-0", "1-1", "2-0", "2-1"]
    assert all(isinstance(r, dict) for r in rows)
    assert client._runner.keep_tweets is False


def test_a_save_holds_each_page_before_the_stream_ends(tmp_path):
    client = _client(tmp_path)
    rows = client.iter_search("bitcoin", since="2026-02-01", until="2026-02-02", save=True, save_name="out")
    first = next(rows)
    assert first["tweet_id"] == "0-0"
    with open(tmp_path / "out.csv", newline="", encoding="utf-8") as handle:
        saved = [r["tweet_id"] for r in csv.DictReader(handle)]
    # The first page is on disk while the consumer still holds its first row.
    assert saved[:2] == ["0-0", "0-1"]
    rows.close()


def test_aiter_search_is_an_async_generator_of_the_same_rows(tmp_path):
    client = _client(tmp_path)

    async def consume():
        return [r["tweet_id"] async for r in client.aiter_search("bitcoin", since="2026-02-01", until="2026-02-02")]

    assert asyncio.run(consume()) == ["0-0", "0-1", "1-0", "1-1", "2-0", "2-1"]
