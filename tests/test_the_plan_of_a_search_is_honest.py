"""The plan of a search is honest: a child interval is an open task, and bounds inside the query split the run.

1. When X ends a chain on a full page with no cursor, the run splits the interval and queues the children. The
   children did not enter `tasks_total`, so a child that never ran left the run "completed", and a completed run
   deletes its resume checkpoint: the tweets of that range were lost, and `resume=True` started from zero.
2. With `since:` and `until:` inside the query, the builder added no bound, so every interval of the split sent the
   same window: five intervals read the same pages five times and spent five times the requests.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from Scweet.models import SearchRequest, SearchResult, TweetRecord
from Scweet.query import build_effective_search_query, normalize_search_input
from Scweet.runner import Runner

from test_runner import _FakeAccountsRepo, _FakeRunsRepo, _runner_config


def _tweets(n, start_id):
    newest = datetime(2026, 2, 1, 23, 0, 0)
    return [
        TweetRecord(
            tweet_id=str(start_id + k),
            text="t",
            timestamp=(newest - timedelta(minutes=k)).strftime("%a %b %d %H:%M:%S +0000 %Y"),
        )
        for k in range(n)
    ]


def test_a_child_interval_that_never_ran_leaves_the_run_unfinished():
    class _TruncatedThenDown:
        def __init__(self):
            self.calls = 0

        async def search_tweets(self, request):
            self.calls += 1
            if self.calls == 1:
                # A full page with no cursor: X truncated the chain while tweets remain.
                return {"result": SearchResult(tweets=_tweets(20, 1000)), "cursor": None, "status_code": 200,
                        "headers": {}}
            return {"result": SearchResult(), "cursor": None, "status_code": 599, "headers": {},
                    "text_snippet": "network down"}

    runs = _FakeRunsRepo()
    runner = Runner(
        config=_runner_config(n_splits=1, concurrency=1, min_interval_s=60),
        repos={"accounts_repo": _FakeAccountsRepo(["acct-a"]), "runs_repo": runs},
        engines={"api_engine": _TruncatedThenDown()},
        outputs=None,
    )
    request = SearchRequest(since="2026-02-01_00:00:00_UTC", until="2026-02-02_00:00:00_UTC", search_query="x")
    result = asyncio.run(runner.run_search(request))

    assert result.stats.tweets_count == 20
    assert result.stats.tasks_total > 1
    assert runs.finalized[-1]["status"] == "failed"


def test_bounds_inside_the_query_give_each_interval_its_own_window():
    sent = []

    class _Capture:
        async def search_tweets(self, request):
            sent.append(build_effective_search_query(normalize_search_input(request)[0]))
            return {"result": SearchResult(tweets=_tweets(1, 5000 + len(sent))), "cursor": None,
                    "status_code": 200, "headers": {}}

    runner = Runner(
        config=_runner_config(n_splits=5, concurrency=1, min_interval_s=60),
        repos={"accounts_repo": _FakeAccountsRepo(["acct-a"]), "runs_repo": _FakeRunsRepo()},
        engines={"api_engine": _Capture()},
        outputs=None,
    )
    request = SearchRequest(
        since="2026-11-01", until="2026-12-01", search_query="bitcoin since:2024-01-01 until:2024-02-01"
    )
    asyncio.run(runner.run_search(request))

    assert len(sent) == 5
    assert len(set(sent)) == 5, f"the intervals sent {len(set(sent))} distinct windows: {sent}"
    assert all("2024-01" in q for q in sent)
    assert all(q.count("since:") == 1 and q.count("until:") == 1 for q in sent)


def test_x_reads_until_as_exclusive_so_a_lifted_date_starts_its_day():
    lifted = Runner._lift_query_bounds(SearchRequest(since="2026-11-01", search_query="nasa until:2024-02-01"))
    assert lifted.until == "2024-02-01_00:00:00_UTC"
    assert lifted.search_query == "nasa"
