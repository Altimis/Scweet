"""Two processes on one state file, five workers that start together, and a refreshed manifest one hour later.

1. `acquire_leases` read an account and then wrote the lease on that row. A second process could lease the same
   account between the two steps, and the write replaced its lease: both processes used one account at twice its rate.
2. Five workers that started together each built the transaction id, and each build loaded x.com/home with the
   cookies of an account: five page loads where one is enough.
3. `refresh_manifest()` stored the live ids for `manifest_ttl_s` (1 hour). After that, the engine used the bundled ids
   again, X answered 404, and every account rested for a cause that was not the account.
"""

from __future__ import annotations

import asyncio
import threading
import time

from Scweet.manifest import ManifestProvider
from Scweet.repos import AccountsRepo
from Scweet.transaction import TransactionIdProvider


def _repo(db_path):
    repo = AccountsRepo(db_path, require_auth_material=True)
    repo.upsert_account({"username": "only", "auth_token": "a" * 40, "csrf": "c" * 32,
                         "cookies_json": {"auth_token": "a" * 40, "ct0": "c" * 32}, "status": 1})
    return repo


def test_a_lease_never_replaces_the_lease_of_another_process(tmp_path, monkeypatch):
    db_path = str(tmp_path / "state.db")
    other_process = _repo(db_path)
    this_process = AccountsRepo(db_path, require_auth_material=True)

    first = other_process.acquire_leases(1, run_id="other", worker_id_prefix="w")
    assert [a["username"] for a in first] == ["only"]

    # This process read the row before the other process wrote its lease: its select still sees the account free.
    stale_read = [c for c in AccountsRepo._eligible_clauses(this_process, time.time())][:2]
    monkeypatch.setattr(this_process, "_eligible_clauses", lambda now_ts: stale_read)

    second = this_process.acquire_leases(1, run_id="this", worker_id_prefix="w")

    assert second == []
    leases = other_process.eligibility_diagnostics()
    assert leases["blocked_counts"].get("leased") == 1
    assert other_process.heartbeat(first[0]["lease_id"], extend_by_s=60), "the first lease must still hold"


def test_workers_that_start_together_build_the_transaction_id_once(monkeypatch):
    builds = []

    class _Generator:
        def generate_transaction_id(self, method, path):
            return "tx"

    def slow_build(self):
        builds.append(1)
        time.sleep(0.2)  # the page loads of x.com
        return _Generator()

    monkeypatch.setattr(TransactionIdProvider, "_build_client_transaction", slow_build)
    provider = TransactionIdProvider(cookie_sets=[{"username": "a", "cookies": {"auth_token": "x", "ct0": "y"}}])
    workers = [threading.Thread(target=provider.generate, kwargs={"method": "GET", "path": "/q"}) for _ in range(5)]
    [w.start() for w in workers]
    [w.join() for w in workers]

    assert len(builds) == 1


def test_a_refreshed_manifest_outlives_its_ttl(tmp_path):
    provider = ManifestProvider(str(tmp_path / "state.db"), None, ttl_s=1)
    fresh = asyncio.run(provider.get_manifest()).model_dump(mode="json")
    fresh["query_ids"]["search_timeline"] = "FRESH_ID_FROM_REFRESH"
    provider.repo.set_cached("x-live-scrape", fresh, ttl_s=1)  # what refresh_manifest() stores

    time.sleep(1.2)

    assert asyncio.run(provider.get_manifest()).query_ids["search_timeline"] == "FRESH_ID_FROM_REFRESH"
    assert provider.get_manifest_sync().query_ids["search_timeline"] == "FRESH_ID_FROM_REFRESH"
