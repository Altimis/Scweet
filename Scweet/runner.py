from __future__ import annotations

import asyncio
from datetime import datetime
import hashlib
import inspect
import json
import logging
import re
import time
from typing import Any, Optional
import uuid

from .cooldown import (
    compute_cooldown,
    effective_status_with_rate_limit_headers,
    parse_rate_limit_remaining,
    parse_rate_limit_reset,
)
from .exceptions import (
    AccountPoolExhausted,
    AccountSessionBuildError,
    AuthError,
    EngineError,
    NetworkError,
    ProxyError,
    RateLimitError,
    RunFailed,
)
from .account_session import fill_proxy_session_placeholder
from .http_utils import (
    NO_SIGNATURE_CAUSE,
    NO_SIGNATURE_DETAIL,
    SEARCH_REFUSED_STATUS,
    UNSIGNED_REQUEST_STATUS,
    apply_proxies_to_session,
    normalize_http_proxies,
)
from .limiter import TokenBucketLimiter
from .models import ProfileTimelineRequest, RunStats, SearchRequest, SearchResult
from .queue import InMemoryTaskQueue
from .resume import SearchProgress, load_search_progress
from .streaming import CountingSink
from .scheduler import (
    build_tasks_for_intervals,
    narrow_interval,
    parse_tweet_time,
    split_time_intervals,
    subdivide_interval,
)

_TS_FMT = "%Y-%m-%d_%H:%M:%S_UTC"
# `since:2024-01-01` or `until:2024-01-01_12:00:00_UTC` inside a raw query.
_IN_QUERY_BOUND = re.compile(
    r"(?<![A-Za-z0-9_])(since|until):(\d{4}-\d{2}-\d{2}(?:_\d{2}:\d{2}:\d{2})?(?:_UTC)?)(?=\s|$)",
    re.IGNORECASE,
)
_DATE_FMT = "%Y-%m-%d"
_AUTH_ERROR_CODES = {401, 403}
# A status that names the account or its request, and not the interval: a signed 404, a lock, a refused search.
# The interval retries on another account; before, these statuses failed the interval with 0 retries.
_MOVE_TO_ANOTHER_ACCOUNT_CODES = {404, 423, SEARCH_REFUSED_STATUS}  # 423 is ACCOUNT_LOCKED_STATUS of api_engine.py
_TRANSIENT_CODES = {429, 598, 599, UNSIGNED_REQUEST_STATUS}
_MAX_ERROR_EVENTS = 50
logger = logging.getLogger(__name__)


def _resolve(container: Any, *names: str) -> Any:
    if container is None:
        return None
    if isinstance(container, dict):
        for name in names:
            if name in container:
                return container[name]
        return None
    for name in names:
        if hasattr(container, name):
            return getattr(container, name)
    return None


def _cfg(config: Any, key: str, default: Any) -> Any:
    if config is None:
        return default
    if isinstance(config, dict):
        value = config.get(key)
        return value if value is not None else default
    value = getattr(config, key, None)
    return value if value is not None else default


from .utils import normalize_proxy_payload as _normalize_proxy_payload


def _is_transient_status(status_code: int) -> bool:
    if status_code in _TRANSIENT_CODES:
        return True
    return 500 <= status_code < 600


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


def _truncate(value: Any, *, limit: int = 240) -> str:
    text = str(value or "")
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


async def _append_error_event(
    events: Optional[list[dict[str, Any]]],
    lock: Optional[asyncio.Lock],
    event: dict[str, Any],
) -> None:
    if events is None:
        return
    if lock is None:
        if len(events) < _MAX_ERROR_EVENTS:
            events.append(event)
        return
    async with lock:
        if len(events) < _MAX_ERROR_EVENTS:
            events.append(event)


async def _bootstrap_token_async(auth_token: str, timeout_s: int = 30, *, proxy: Any = None) -> Optional[dict]:
    from .auth import bootstrap_cookies_from_auth_token
    from .async_tools import call_in_thread

    return await call_in_thread(
        bootstrap_cookies_from_auth_token,
        auth_token,
        timeout_s=timeout_s,
        proxy=proxy,
    )



class Runner:
    def __init__(self, config, repos, engines, outputs):
        self._sensitive_setting_done: set[Any] = set()
        self.config = config
        self.outputs = outputs

        self.accounts_repo = _resolve(repos, "accounts_repo", "accounts")
        self.runs_repo = _resolve(repos, "runs_repo", "runs")
        self.resume_repo = _resolve(repos, "resume_repo", "resume")

        self.search_engine = self._resolve_engine(engines, "search_tweets")
        self.profile_engine = self._resolve_engine(engines, "get_profiles")
        self.profile_timeline_engine = self._resolve_engine(engines, "get_profile_tweets")
        self.follows_engine = self._resolve_engine(engines, "get_follows")
        self.tweet_lookup_engine = self._resolve_engine(engines, "get_tweet_info")
        self.tweet_replies_engine = self._resolve_engine(engines, "get_tweet_replies")
        self.reposters_engine = self._resolve_engine(engines, "get_reposters")
        self.user_ids_engine = self._resolve_engine(engines, "get_users_by_ids")
        self.search_users_engine = self._resolve_engine(engines, "search_users")
        self.trending_engine = self._resolve_engine(engines, "get_trending")
        self.account_session_builder = _resolve(engines, "account_session_builder", "session_builder")

        self.queue_cls = InMemoryTaskQueue
        self._repair_attempted_keys: set[str] = set()
        self._repair_source_records: Optional[list[dict[str, Any]]] = None
        self._repair_policy_logged_none: bool = False

    def _resolve_engine(self, engines: Any, method_name: str):
        direct = engines if hasattr(engines, method_name) else None
        if direct is not None:
            return direct

        for candidate_name in (
            "engine",
            "search_engine",
            "api_engine",
            "browser_engine",
            "api",
            "browser",
            "selected_engine",
        ):
            candidate = _resolve(engines, candidate_name)
            if candidate is not None and hasattr(candidate, method_name):
                return candidate
        return None

    async def run_search(
        self,
        search_request,
        on_tweets_batch: Optional[Any] = None,
        *,
        keep_tweets: bool = True,
    ):
        """Run a search. With ``keep_tweets=False`` the run counts its tweets and holds none: the caller receives
        each page through ``on_tweets_batch``, and the result carries the stats and an empty list."""
        # Reset per-run repair state to keep repair attempts bounded.
        self._repair_attempted_keys = set()
        self._repair_source_records = None
        self._repair_policy_logged_none = False

        request = self._lift_query_bounds(self._coerce_search_request(search_request))
        if self.search_engine is None:
            raise EngineError("No search engine available for run_search")
        if self.accounts_repo is None:
            raise AccountPoolExhausted("No accounts repository available")
        global_limit = self._normalize_global_limit(request.limit)

        normalized_since, normalized_until = self._normalize_bounds(request.since, request.until)
        base_query = request.model_dump()
        base_query["since"] = normalized_since
        base_query["until"] = normalized_until
        hash_payload = dict(base_query)
        hash_payload.pop("query_hash", None)
        hash_payload.pop("initial_cursor", None)

        request_query_hash = request.query_hash if isinstance(request.query_hash, str) else None
        if request_query_hash and request_query_hash.strip():
            query_hash = request_query_hash.strip()
        else:
            query_hash = self._query_hash(hash_payload)

        # Every search keeps a checkpoint, not only one with resume=True: the first run of an interrupted search is
        # the one that has to write it.
        resume_checkpoint_enabled = bool(
            query_hash and self.resume_repo is not None and hasattr(self.resume_repo, "save_checkpoint")
        )
        resumed = load_search_progress(self.resume_repo, query_hash) if (request.resume and query_hash) else None
        if resumed and resumed.get("intervals"):
            base_query["since"] = resumed.get("since") or base_query["since"]
            base_query["until"] = resumed.get("until") or base_query["until"]
            logger.info("Resuming %d open intervals of the interrupted search", len(resumed["intervals"]))

        _q_display = str(base_query.get("search_query") or "")[:80]
        _since_display = base_query["since"][:10] if base_query.get("since") else "?"
        _until_display = base_query["until"][:10] if base_query.get("until") else "?"
        _limit_display = str(global_limit) if global_limit is not None else "unlimited"
        logger.info(
            "Starting search: query=%r since=%s until=%s limit=%s",
            _q_display,
            _since_display,
            _until_display,
            _limit_display,
        )

        run_id = str(uuid.uuid4())
        stats = RunStats(tweets_count=0, tasks_total=0, tasks_done=0, tasks_failed=0, retries=0)
        collected_tweets: Any = [] if keep_tweets else CountingSink()
        queue: Optional[InMemoryTaskQueue] = None
        workers: list[asyncio.Task] = []
        worker_results: list[Any] = []
        failure: Optional[BaseException] = None
        stats_lock = asyncio.Lock()
        global_stop_event = asyncio.Event()
        callback_lock: Optional[asyncio.Lock] = asyncio.Lock() if on_tweets_batch is not None else None
        leased_accounts: dict[str, dict[str, Any]] = {}
        handed_off_lease_ids: set[str] = set()
        error_events: list[dict[str, Any]] = []
        error_lock = asyncio.Lock()
        progress: Optional[SearchProgress] = None

        try:
            if self.runs_repo is not None and hasattr(self.runs_repo, "create_run"):
                created = await _maybe_await(self.runs_repo.create_run(query_hash, base_query))
                if created:
                    run_id = str(created)

            n_intervals = max(1, int(_cfg(self.config, "n_splits", 1)))
            min_interval_s = max(1, int(_cfg(self.config, "scheduler_min_interval_s", 300)))

            # Lease before the split: the continuation of an interval is serial, so the split is the only
            # source of parallelism across accounts, and it must give every account initial work.
            concurrency = max(1, int(_cfg(self.config, "concurrency", n_intervals or 1)))
            workers_requested = concurrency
            accounts = await self._acquire_leases_with_wait(workers_requested, run_id)
            if not accounts:
                stats.tasks_failed = stats.tasks_total
                _diag: dict[str, Any] = {}
                try:
                    _diag = self.accounts_repo.eligibility_diagnostics()
                except Exception:
                    pass
                _total = _diag.get("total", "?")
                _blocked = _diag.get("blocked_counts", {})
                _detail = ", ".join(f"{k}={v}" for k, v in sorted(_blocked.items())) if _blocked else "no accounts in pool"
                raise AccountPoolExhausted(
                    f"No eligible accounts (total={_total}, {_detail}). "
                    "Check your credentials or wait for cooldowns to expire."
                )
            for account in accounts:
                lease_id = str(account.get("lease_id") or "").strip()
                if lease_id:
                    leased_accounts[lease_id] = account
                logger.info("Account leased username=%s", account.get("username"))
                logger.debug(
                    "Account lease detail id=%s lease_id=%s",
                    account.get("id"),
                    account.get("lease_id"),
                )

            priority = int(_cfg(self.config, "priority", 1))
            if resumed and resumed.get("intervals"):
                # The open intervals of the interrupted run, each from its own cursor.
                open_intervals = resumed["intervals"]
                tasks = build_tasks_for_intervals(
                    base_query, run_id, priority, [(i["since"], i["until"]) for i in open_intervals]
                )
                for task, interval in zip(tasks, open_intervals):
                    if interval.get("cursor"):
                        task.setdefault("query", {})["cursor"] = interval["cursor"]
            else:
                # At least one interval per account; split_time_intervals caps the count at the floor.
                effective_splits = max(n_intervals, len(accounts))
                intervals = split_time_intervals(
                    base_query["since"],
                    base_query["until"],
                    effective_splits,
                    min_interval_s,
                )
                tasks = build_tasks_for_intervals(base_query, run_id, priority, intervals)
                if request.initial_cursor and tasks:
                    first_query = tasks[0].setdefault("query", {})
                    first_query["cursor"] = request.initial_cursor
            stats.tasks_total = len(tasks)
            if resume_checkpoint_enabled:
                progress = SearchProgress(self.resume_repo, query_hash, base_query["since"], base_query["until"])
                progress.add(tasks)
                progress.save()

            queue = self.queue_cls(stop_event=global_stop_event)
            await queue.enqueue(tasks)

            seen_tweet_ids: set[str] = set()

            def spawn_worker(account: dict[str, Any]) -> asyncio.Task:
                lease_id = str(account.get("lease_id") or "").strip()
                if lease_id:
                    leased_accounts[lease_id] = account
                    handed_off_lease_ids.add(lease_id)
                worker = asyncio.create_task(
                    self._run_worker_with_heartbeat(
                        worker_id=f"acct:{len(workers)}",
                        account=account,
                        queue=queue,
                        stats=stats,
                        stats_lock=stats_lock,
                        tweets_out=collected_tweets,
                        seen_tweet_ids=seen_tweet_ids,
                        query_hash=query_hash,
                        progress=progress,
                        global_limit=global_limit,
                        stop_event=global_stop_event,
                        error_events=error_events,
                        error_lock=error_lock,
                        on_tweets_batch=on_tweets_batch,
                        callback_lock=callback_lock,
                    )
                )
                workers.append(worker)
                return worker

            for account in accounts:
                spawn_worker(account)

            worker_results = await self._supervise_workers(
                workers=list(workers),
                spawn_worker=spawn_worker,
                queue=queue,
                stop_event=global_stop_event,
                concurrency=concurrency,
                run_id=run_id,
            )
        except BaseException as exc:
            failure = exc
        finally:
            if workers:
                pending = [worker for worker in workers if not worker.done()]
                for worker in pending:
                    worker.cancel()
                if pending:
                    drained = await asyncio.gather(*pending, return_exceptions=True)
                    if not worker_results:
                        worker_results = list(drained)

            await self._emergency_release_leases(
                leased_accounts=leased_accounts,
                handed_off_lease_ids=handed_off_lease_ids,
            )

            if queue is not None:
                queue.cancel_pending()

            stats.tweets_count = len(collected_tweets)
            limit_reached = self._is_limit_reached(global_limit, stats.tweets_count)
            final_status = self._final_status(stats, worker_results, failure, limit_reached=limit_reached)

            if self.runs_repo is not None and hasattr(self.runs_repo, "finalize_run"):
                await _maybe_await(
                    self.runs_repo.finalize_run(
                        run_id,
                        final_status,
                        stats.tweets_count,
                        stats.model_dump(),
                    )
                )
            if (
                resume_checkpoint_enabled
                and final_status == "completed"
                and not limit_reached
                and self.resume_repo is not None
                and hasattr(self.resume_repo, "clear_checkpoint")
            ):
                # Completed run means the planned interval set finished, so the cursor checkpoint
                # is no longer needed for continuation.
                try:
                    await _maybe_await(self.resume_repo.clear_checkpoint(query_hash))
                except Exception:
                    pass

        if failure is not None:
            raise failure

        unresolved = max(0, stats.tasks_total - stats.tasks_done - stats.tasks_failed)
        if stats.tweets_count == 0 and (stats.tasks_failed > 0 or unresolved > 0):
            summary = self._build_run_failure_summary(
                stats,
                unresolved=unresolved,
                error_events=error_events,
            )
            raise self._classify_run_failure(summary, error_events=error_events)

        return SearchResult(tweets=collected_tweets if keep_tweets else [], stats=stats)

    def _ramp_stage(self, account: dict[str, Any]) -> Optional[tuple[float, int, float, float]]:
        """The ramp stage of a young account, or None when the ramp is off or the account is past its last stage."""
        if not bool(_cfg(self.config, "young_account_ramp", False)):
            return None
        try:
            first_used_at = float(account.get("first_used_at") or 0.0)
        except Exception:
            return None
        if first_used_at <= 0:
            return None
        age_h = (time.time() - first_used_at) / 3600.0
        for stage in _cfg(self.config, "young_account_ramp_stages", []) or []:
            if age_h < float(stage[0]):
                return (float(stage[0]), int(stage[1]), float(stage[2]), float(stage[3]))
        return None

    async def _supervise_workers(
        self,
        *,
        workers: list[asyncio.Task],
        spawn_worker: Any,
        queue: InMemoryTaskQueue,
        stop_event: asyncio.Event,
        concurrency: int,
        run_id: Optional[str],
    ) -> list[Any]:
        """Keep the run alive while it has work: replace each worker that leaves, and wait for a cooldown.

        A worker leaves at the rate-limit margin of its account and after an error. X allows 50 search requests
        in 15 minutes for each account (measured 2026-08-31), so a run that never replaced a worker ended at the
        first window: one account and a limit of 5,000 gave 960 tweets and no error. While tasks remain, this loop
        leases a free account for each missing worker. When no worker runs and no account is free, it waits for
        the earliest account that rests for the rate limit, up to `run_wait_max_s`, and logs when it returns.

        It does not wait for an account that rests after a network or an auth failure. Without a network, every
        account rests 120 s after each failure, and a wait there turned an error of a few seconds into one of six
        minutes.
        """
        wait_max_s = max(0.0, float(_cfg(self.config, "run_wait_max_s", 1200.0)))
        poll_s = max(0.5, float(_cfg(self.config, "pool_wait_poll_s", 5.0)))
        results: list[Any] = []
        active: set[asyncio.Task] = set(workers)
        waited_s = 0.0
        wait_logged = False
        # A queue class without has_work keeps the old rule: the run ends when its first workers end.
        has_work = getattr(queue, "has_work", None) or (lambda: False)

        def collect(done: set[asyncio.Task]) -> None:
            for task in done:
                if task.cancelled():
                    results.append(asyncio.CancelledError())
                elif task.exception() is not None:
                    results.append(task.exception())
                else:
                    results.append(task.result())

        while True:
            work_left = not stop_event.is_set() and has_work()
            if active:
                # Poll while a worker slot is free and work remains, so an account that returns from its
                # cooldown joins the run; otherwise sleep until a worker ends.
                timeout = poll_s if (work_left and len(active) < concurrency) else None
                done, active = await asyncio.wait(active, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                collect(done)
                work_left = not stop_event.is_set() and has_work()
            if not work_left:
                if active:
                    continue
                return results
            if len(active) >= concurrency:
                continue

            accounts = list(
                await _maybe_await(
                    self.accounts_repo.acquire_leases(concurrency - len(active), run_id=run_id, worker_id_prefix="w")
                )
                or []
            )
            if accounts:
                for account in accounts:
                    logger.info("Account leased username=%s", account.get("username"))
                    active.add(spawn_worker(account))
                waited_s = 0.0
                wait_logged = False
                continue
            if active:
                continue

            next_at = None
            if hasattr(self.accounts_repo, "next_available_at"):
                try:
                    next_at = await _maybe_await(
                        self.accounts_repo.next_available_at(cooldown_reasons=("rate_limit",))
                    )
                except Exception:
                    next_at = None
            remaining_s = wait_max_s - waited_s
            if next_at is None:
                return results
            if next_at - time.time() > remaining_s:
                logger.warning(
                    "Every account rests until %s, beyond run_wait_max_s (%.0fs). The run stops with work left.",
                    time.strftime("%H:%M:%S", time.localtime(next_at)),
                    wait_max_s,
                )
                return results
            if remaining_s <= 0:
                logger.warning(
                    "No account returned within run_wait_max_s (%.0fs). The run stops with work left.", wait_max_s
                )
                return results
            if not wait_logged:
                when = time.strftime("%H:%M:%S", time.localtime(next_at))
                logger.info(
                    "Every account rests (X allows 50 searches in 15 minutes for each account). "
                    "The run continues when the next account returns, at %s.",
                    when,
                )
                wait_logged = True
            sleep_s = min(poll_s, remaining_s)
            await asyncio.sleep(sleep_s)
            waited_s += sleep_s

    def _runtime_options_for_bootstrap(self) -> dict[str, Any]:
        return {
            "proxy": _cfg(self.config, "proxy", None),
        }

    async def _acquire_leases_with_wait(self, workers_requested: int, run_id: Optional[str]) -> list:
        """Lease accounts, and wait a bounded time for a cooldown to expire when the pool is empty.

        A cooldown expires, so a run that finds every account on a cooldown does not have to fail. It waits up
        to `pool_wait_max_s` and retries every `pool_wait_poll_s`. The retry picks up the first account whose
        cooldown expired. `pool_wait_max_s` of 0 keeps the old behaviour, which fails at once.
        """
        max_wait = max(0.0, float(_cfg(self.config, "pool_wait_max_s", 120.0)))
        poll_s = max(0.5, float(_cfg(self.config, "pool_wait_poll_s", 5.0)))
        waited = 0.0
        while True:
            accounts = list(
                await _maybe_await(
                    self.accounts_repo.acquire_leases(
                        workers_requested,
                        run_id=run_id,
                        worker_id_prefix="w",
                    )
                )
                or []
            )
            if accounts or waited >= max_wait:
                return accounts
            if waited == 0.0 and hasattr(self.accounts_repo, "next_available_at"):
                # Do not wait for an account that cannot return in time: with no usable account at all, a new
                # user waited 120 s for the error.
                try:
                    next_at = await _maybe_await(self.accounts_repo.next_available_at())
                except Exception:
                    next_at = time.time()
                if next_at is None or next_at - time.time() > max_wait:
                    return accounts
            sleep_s = min(poll_s, max_wait - waited)
            logger.info(
                "No eligible account now. Waiting %.0fs for a cooldown to expire (waited %.0f of %.0f).",
                sleep_s,
                waited,
                max_wait,
            )
            await asyncio.sleep(sleep_s)
            waited += sleep_s

    async def _proxy_smoke_check(self, proxy: Any, *, url: str, timeout_s: float) -> tuple[bool, int, str]:
        """Check proxy health with a clean HTTP call (no account cookies/headers)."""

        proxies = normalize_http_proxies(proxy)
        if not proxies:
            return True, 0, ""

        from .async_tools import call_in_thread

        impersonate_raw = _cfg(self.config, "api_http_impersonate", None)
        impersonate = None
        if impersonate_raw is not None and str(impersonate_raw).strip():
            impersonate = str(impersonate_raw).strip()

        def _check_sync() -> tuple[bool, int, str]:
            try:
                from curl_cffi.requests import Session as CurlSession
            except Exception as exc:
                return False, 599, f"curl_cffi_unavailable:{exc.__class__.__name__}"

            kwargs: dict[str, Any] = {"timeout": timeout_s}
            if impersonate is not None:
                kwargs["impersonate"] = impersonate

            session = None
            try:
                try:
                    session = CurlSession(proxies=proxies, **kwargs)
                except TypeError:
                    session = CurlSession(**kwargs)
                    apply_proxies_to_session(session, proxies)

                # Ensure we don't mix with env proxy variables.
                apply_proxies_to_session(session, proxies)

                response = session.get(url, timeout=timeout_s, allow_redirects=True)
                status_code = int(getattr(response, "status_code", 0) or 0)
                snippet = str(getattr(response, "text", "") or "")[:200]

                if status_code == 407:
                    return False, status_code, "proxy_auth_required"
                return True, status_code, snippet
            except Exception as exc:
                return False, 599, str(exc)
            finally:
                if session is not None and hasattr(session, "close"):
                    try:
                        session.close()
                    except Exception:
                        pass

        return await call_in_thread(_check_sync)

    def _load_repair_source_records(self) -> list[dict[str, Any]]:
        if self._repair_source_records is not None:
            return list(self._repair_source_records)

        records: list[dict[str, Any]] = []
        try:
            from .auth import load_accounts_txt, load_env_account

            accounts_file = _cfg(self.config, "accounts_file", None)
            env_path = _cfg(self.config, "env_path", None)
            if isinstance(accounts_file, str) and accounts_file.strip():
                records.extend(load_accounts_txt(accounts_file))
            if isinstance(env_path, str) and env_path.strip():
                records.extend(load_env_account(env_path))
        except Exception:
            records = []

        self._repair_source_records = list(records)
        return list(records)

    async def _attempt_account_repair(self, account: dict[str, Any], status_code: int) -> bool:
        if status_code not in _AUTH_ERROR_CODES:
            return False
        if self.accounts_repo is None or not hasattr(self.accounts_repo, "upsert_account"):
            return False

        allow_token_bootstrap = True

        username = account.get("username")
        auth_token = account.get("auth_token")
        key = str(username or auth_token or account.get("id") or "")
        if not key:
            return False
        if key in self._repair_attempted_keys:
            return False
        self._repair_attempted_keys.add(key)

        runtime_options = self._runtime_options_for_bootstrap()

        # Token-first repair.
        if allow_token_bootstrap and isinstance(auth_token, str) and auth_token.strip():
            proxy_for_token = _normalize_proxy_payload(account.get("proxy_json") or account.get("proxy"))
            if proxy_for_token is None:
                proxy_for_token = _normalize_proxy_payload(runtime_options.get("proxy"))
            try:
                cookies = await _bootstrap_token_async(auth_token.strip(), timeout_s=30, proxy=proxy_for_token)
            except Exception:
                cookies = None
            if cookies:
                from .auth import normalize_account_record

                normalized = normalize_account_record({"username": username or key, "cookies": cookies})
                try:
                    self.accounts_repo.upsert_account(normalized)
                except Exception as exc:
                    # The write is the repair. A swallowed error here left the pool without the account and
                    # the next line logged success, so an operator believed the account was back.
                    logger.warning(
                        "Account repair failed to write username=%s: %s",
                        username or "<unknown>",
                        exc,
                    )
                    return False
                logger.info("Account repair succeeded via auth_token username=%s", username or "<unknown>")
                return True

        logger.info(
            "Account repair not possible or failed username=%s status_code=%s",
            username or "<unknown>",
            status_code,
        )
        return False

    async def run_profiles(self, profile_request, on_profiles_batch: Optional[Any] = None):
        if self.profile_engine is None:
            raise EngineError("No engine available for run_profiles")
        get_profiles_fn = self.profile_engine.get_profiles
        if self._supports_kwarg(get_profiles_fn, "on_profiles_batch"):
            return await _maybe_await(get_profiles_fn(profile_request, on_profiles_batch=on_profiles_batch))
        return await _maybe_await(get_profiles_fn(profile_request))

    async def run_profile_tweets(
        self,
        profile_timeline_request,
        on_tweets_page: Optional[Any] = None,
        *,
        keep_tweets: bool = True,
    ):
        if self.profile_timeline_engine is None:
            raise EngineError("No engine available for run_profile_tweets")
        request = self._coerce_profile_timeline_request(profile_timeline_request)
        get_profile_tweets_fn = self.profile_timeline_engine.get_profile_tweets
        kwargs: dict[str, Any] = {}
        if self._supports_kwarg(get_profile_tweets_fn, "on_tweets_page"):
            kwargs["on_tweets_page"] = on_tweets_page
        if not keep_tweets and self._supports_kwarg(get_profile_tweets_fn, "keep_tweets"):
            kwargs["keep_tweets"] = False
        response = await _maybe_await(get_profile_tweets_fn(request, **kwargs))
        if isinstance(response, dict):
            payload = dict(response)
            result_obj = payload.get("result")
            if isinstance(result_obj, SearchResult):
                return payload
            payload["result"] = SearchResult()
            return payload
        if isinstance(response, SearchResult):
            return {
                "result": response,
                "resume_cursors": {},
                "completed": True,
                "limit_reached": False,
            }
        return {
            "result": SearchResult(),
            "resume_cursors": {},
            "completed": True,
            "limit_reached": False,
        }

    async def run_follows(
        self,
        follows_request,
        on_follows_page: Optional[Any] = None,
        *,
        keep_follows: bool = True,
    ):
        if self.follows_engine is None:
            raise EngineError("No engine available for run_follows")
        get_follows_fn = self.follows_engine.get_follows
        kwargs: dict[str, Any] = {}
        if self._supports_kwarg(get_follows_fn, "on_follows_page"):
            kwargs["on_follows_page"] = on_follows_page
        if not keep_follows and self._supports_kwarg(get_follows_fn, "keep_follows"):
            kwargs["keep_follows"] = False
        return await _maybe_await(get_follows_fn(follows_request, **kwargs))

    async def run_tweet_info(self, tweet_lookup_request):
        if self.tweet_lookup_engine is None:
            raise EngineError("No engine available for run_tweet_info")
        return await _maybe_await(self.tweet_lookup_engine.get_tweet_info(tweet_lookup_request))

    async def run_tweet_replies(self, tweet_replies_request):
        if self.tweet_replies_engine is None:
            raise EngineError("No engine available for run_tweet_replies")
        return await _maybe_await(self.tweet_replies_engine.get_tweet_replies(tweet_replies_request))

    async def run_reposters(self, reposters_request):
        if self.reposters_engine is None:
            raise EngineError("No engine available for run_reposters")
        return await _maybe_await(self.reposters_engine.get_reposters(reposters_request))

    async def run_users_by_ids(self, user_ids_request):
        if self.user_ids_engine is None:
            raise EngineError("No engine available for run_users_by_ids")
        return await _maybe_await(self.user_ids_engine.get_users_by_ids(user_ids_request))

    async def run_search_users(self, search_users_request):
        if self.search_users_engine is None:
            raise EngineError("No engine available for run_search_users")
        return await _maybe_await(self.search_users_engine.search_users(search_users_request))

    async def run_trending(self):
        if self.trending_engine is None:
            raise EngineError("No engine available for run_trending")
        return await _maybe_await(self.trending_engine.get_trending())

    async def _run_worker_with_heartbeat(
        self,
        *,
        worker_id: str,
        account: dict[str, Any],
        queue: InMemoryTaskQueue,
        stats: RunStats,
        stats_lock: asyncio.Lock,
        tweets_out: list[Any],
        seen_tweet_ids: set[str],
        query_hash: Optional[str] = None,
        progress: Optional[SearchProgress] = None,
        global_limit: Optional[int] = None,
        stop_event: Optional[asyncio.Event] = None,
        error_events: Optional[list[dict[str, Any]]] = None,
        error_lock: Optional[asyncio.Lock] = None,
        on_tweets_batch: Optional[Any] = None,
        callback_lock: Optional[asyncio.Lock] = None,
    ) -> None:
        lease_id = str(account.get("lease_id") or "").strip()
        ttl_s = max(1, int(_cfg(self.config, "lease_ttl_s", 120)))
        heartbeat_every_s = max(0.0, float(_cfg(self.config, "lease_heartbeat_s", 30.0)))

        heartbeat_stop = asyncio.Event()
        heartbeat_task: Optional[asyncio.Task] = None
        can_heartbeat = (
            bool(lease_id)
            and heartbeat_every_s > 0
            and self.accounts_repo is not None
            and hasattr(self.accounts_repo, "heartbeat")
        )
        if can_heartbeat:
            logger.debug(
                "Account heartbeat started username=%s id=%s lease_id=%s interval_s=%s ttl_s=%s",
                account.get("username"),
                account.get("id"),
                lease_id,
                heartbeat_every_s,
                ttl_s,
            )
            heartbeat_task = asyncio.create_task(
                self._lease_heartbeat_loop(
                    lease_id=lease_id,
                    account=account,
                    interval_s=heartbeat_every_s,
                    ttl_s=ttl_s,
                    stop_event=heartbeat_stop,
                )
            )

        try:
            await self._search_worker(
                worker_id=worker_id,
                account=account,
                queue=queue,
                stats=stats,
                stats_lock=stats_lock,
                tweets_out=tweets_out,
                seen_tweet_ids=seen_tweet_ids,
                query_hash=query_hash,
                progress=progress,
                global_limit=global_limit,
                stop_event=stop_event,
                error_events=error_events,
                error_lock=error_lock,
                on_tweets_batch=on_tweets_batch,
                callback_lock=callback_lock,
            )
        finally:
            cancelled = False
            if heartbeat_task is not None:
                heartbeat_stop.set()
                try:
                    await heartbeat_task
                except asyncio.CancelledError:
                    cancelled = True
                except Exception:
                    pass
                logger.debug(
                    "Account heartbeat stopped username=%s id=%s lease_id=%s",
                    account.get("username"),
                    account.get("id"),
                    lease_id,
                )
            if cancelled:
                raise asyncio.CancelledError

    async def _lease_heartbeat_loop(
        self,
        *,
        lease_id: str,
        account: dict[str, Any],
        interval_s: float,
        ttl_s: int,
        stop_event: asyncio.Event,
    ) -> None:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
            except asyncio.TimeoutError:
                pass
            if stop_event.is_set():
                break

            try:
                renewed = await _maybe_await(self.accounts_repo.heartbeat(lease_id, extend_by_s=ttl_s))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Account heartbeat failed username=%s id=%s lease_id=%s detail=%s",
                    account.get("username"),
                    account.get("id"),
                    lease_id,
                    str(exc),
                )
                continue

            if not renewed:
                logger.warning(
                    "Account heartbeat failed username=%s id=%s lease_id=%s detail=lease_not_found",
                    account.get("username"),
                    account.get("id"),
                    lease_id,
                )
                break

    async def _emergency_release_leases(
        self,
        *,
        leased_accounts: dict[str, dict[str, Any]],
        handed_off_lease_ids: set[str],
    ) -> None:
        if self.accounts_repo is None or not hasattr(self.accounts_repo, "release"):
            return

        orphaned = []
        for lease_id, account in leased_accounts.items():
            if lease_id in handed_off_lease_ids:
                continue
            orphaned.append((lease_id, account))

        if not orphaned:
            return

        logger.warning("Emergency lease release path engaged count=%s", len(orphaned))
        for lease_id, account in orphaned:
            try:
                released = await _maybe_await(self.accounts_repo.release(lease_id, fields_to_set={}))
            except Exception as exc:
                logger.warning(
                    "Emergency lease release failed username=%s id=%s lease_id=%s detail=%s",
                    account.get("username"),
                    account.get("id"),
                    lease_id,
                    str(exc),
                )
                continue

            if released:
                logger.info(
                    "Emergency lease released username=%s id=%s lease_id=%s",
                    account.get("username"),
                    account.get("id"),
                    lease_id,
                )
            else:
                logger.warning(
                    "Emergency lease release failed username=%s id=%s lease_id=%s detail=lease_not_found",
                    account.get("username"),
                    account.get("id"),
                    lease_id,
                )

    async def _search_worker(
        self,
        *,
        worker_id: str,
        account: dict[str, Any],
        queue: InMemoryTaskQueue,
        stats: RunStats,
        stats_lock: asyncio.Lock,
        tweets_out: list[Any],
        seen_tweet_ids: set[str],
        query_hash: Optional[str] = None,
        progress: Optional[SearchProgress] = None,
        global_limit: Optional[int] = None,
        stop_event: Optional[asyncio.Event] = None,
        error_events: Optional[list[dict[str, Any]]] = None,
        error_lock: Optional[asyncio.Lock] = None,
        on_tweets_batch: Optional[Any] = None,
        callback_lock: Optional[asyncio.Lock] = None,
    ) -> None:
        account_status = 1
        last_headers: Optional[dict[str, Any]] = None
        lease_id = account.get("lease_id")
        account_session = None
        session_meta: dict[str, Any] = {}

        window_request_limit = int(_cfg(self.config, "window_request_limit", 50))
        rate_limit_window_s = float(_cfg(self.config, "rate_limit_window_s", 900.0))
        rate_limit_min_remaining = int(_cfg(self.config, "rate_limit_min_remaining", 2))
        min_delay_s = float(_cfg(self.config, "min_delay_s", 0.0))
        api_page_size = max(1, min(int(_cfg(self.config, "api_page_size", 20)), 100))
        # A young account searches at the stage of its age: a share of the window, a page cap for the day, and a
        # longer gap between two requests. Off unless `young_account_ramp` is on.
        stage = self._ramp_stage(account)
        young_window_cap: Optional[int] = None
        young_daily_cap: Optional[int] = None
        young_stage_spent = False
        used_today = 0
        window_requests = 0
        if stage is not None:
            _hours, young_daily_cap, share, gap_s = stage
            young_window_cap = max(1, int(window_request_limit * share))
            min_delay_s = max(min_delay_s, gap_s)
            if str(account.get("last_reset_date") or "") == time.strftime("%Y-%m-%d", time.gmtime()):
                used_today = int(account.get("daily_requests") or 0)
            logger.info(
                "Young account %s: %d of %d requests in a window, %d pages today (%d used)",
                account.get("username"), young_window_cap, window_request_limit, young_daily_cap, used_today,
            )
        limiter = TokenBucketLimiter(
            capacity=window_request_limit,
            refill_window_s=rate_limit_window_s,
            min_delay_s=min_delay_s,
        )

        retry_base_s = max(0, int(_cfg(self.config, "task_retry_base_s", 1)))
        retry_max_s = max(retry_base_s, int(_cfg(self.config, "task_retry_max_s", 30)))
        max_task_attempts = max(1, int(_cfg(self.config, "max_task_attempts", 3)))
        max_fallback_attempts = max(1, int(_cfg(self.config, "max_fallback_attempts", 3)))
        max_account_switches = max(0, int(_cfg(self.config, "max_account_switches", 2)))
        configured_max_empty_pages = self._coerce_max_empty_pages(
            _cfg(self.config, "max_empty_pages", 1),
            default=1,
        )

        try:
            if self.account_session_builder is not None:
                try:
                    session_build_out = await _maybe_await(self.account_session_builder.build(account))
                    if isinstance(session_build_out, tuple) and len(session_build_out) >= 1:
                        account_session = session_build_out[0]
                        if len(session_build_out) > 1 and isinstance(session_build_out[1], dict):
                            session_meta = dict(session_build_out[1])
                    else:
                        account_session = session_build_out
                except AccountSessionBuildError as exc:
                    account_status = int(exc.status_code)
                    await _append_error_event(
                        error_events,
                        error_lock,
                        {
                            "kind": "session_build",
                            "username": account.get("username"),
                            "account_id": account.get("id"),
                            "lease_id": lease_id,
                            "status_code": exc.status_code,
                            "category": exc.category,
                            "code": exc.code,
                            "reason": exc.reason,
                        },
                    )
                    logger.warning(
                        "Account session build classified username=%s id=%s lease_id=%s category=%s code=%s reason=%s status_code=%s",
                        account.get("username"),
                        account.get("id"),
                        lease_id,
                        exc.category,
                        exc.code,
                        exc.reason,
                        exc.status_code,
                    )
                    return
                except Exception as exc:
                    account_status = 599
                    await _append_error_event(
                        error_events,
                        error_lock,
                        {
                            "kind": "session_build",
                            "username": account.get("username"),
                            "account_id": account.get("id"),
                            "lease_id": lease_id,
                            "status_code": account_status,
                            "category": "transient",
                            "code": "session_build_unexpected_error",
                            "reason": exc.__class__.__name__,
                        },
                    )
                    logger.warning(
                        "Account session build classified username=%s id=%s lease_id=%s category=%s code=%s reason=%s status_code=%s",
                        account.get("username"),
                        account.get("id"),
                        lease_id,
                        "transient",
                        "session_build_unexpected_error",
                        exc.__class__.__name__,
                        account_status,
                    )
                    return
                if (
                    bool(_cfg(self.config, "show_sensitive_content", False))
                    and account_session is not None
                    and hasattr(self.search_engine, "show_sensitive_content")
                    and account.get("username") not in self._sensitive_setting_done
                ):
                    # Once for each account and process: X keeps the setting on the account.
                    self._sensitive_setting_done.add(account.get("username"))
                    try:
                        await self.search_engine.show_sensitive_content(account, session=account_session)
                    except Exception:
                        pass
                logger.info(
                    "Account session ready username=%s cookie_count=%s session_mode=%s",
                    account.get("username"),
                    session_meta.get("cookie_count", "n/a"),
                    session_meta.get("session_mode", "unknown"),
                )

            proxy_check_on_lease = bool(_cfg(self.config, "proxy_check_on_lease", False))
            if proxy_check_on_lease and account_session is not None:
                account_proxy = _normalize_proxy_payload(account.get("proxy_json") or account.get("proxy"))
                if account_proxy is None:
                    account_proxy = _normalize_proxy_payload(_cfg(self.config, "proxy", None))
                # The check must send the same URL as the session: a literal {session} is not a valid
                # session name, and the provider answers 407 for every account.
                account_proxy = fill_proxy_session_placeholder(account_proxy, account)
                has_proxy = normalize_http_proxies(account_proxy) is not None
                if has_proxy:
                    proxy_check_url = str(
                        _cfg(self.config, "proxy_check_url", "https://api.ipify.org?format=json") or ""
                    ).strip() or "https://api.ipify.org?format=json"
                    proxy_check_timeout_s = float(_cfg(self.config, "proxy_check_timeout_s", 10.0))
                    ok, status, detail = await self._proxy_smoke_check(
                        proxy=account_proxy,
                        url=proxy_check_url,
                        timeout_s=proxy_check_timeout_s,
                    )
                    if not ok and status != 407:
                        # One timeout of the exit ended a live run on 2026-12-02 with 0 tweets, and the next
                        # requests of that exit answered. A wrong password (407) does not repair itself.
                        await asyncio.sleep(1.0)
                        ok, status, detail = await self._proxy_smoke_check(
                            proxy=account_proxy,
                            url=proxy_check_url,
                            timeout_s=proxy_check_timeout_s,
                        )
                    if not ok:
                        # The account rests as after a network failure, whatever the status of the check: with no
                        # cooldown (a 407 has none), the run leased the same account again at once, for ever.
                        account_status = 599
                        await _append_error_event(
                            error_events,
                            error_lock,
                            {
                                "kind": "proxy_check",
                                "username": account.get("username"),
                                "account_id": account.get("id"),
                                "lease_id": lease_id,
                                "status_code": int(status or 599),
                                "detail": _truncate(detail),
                                "url": proxy_check_url,
                            },
                        )
                        logger.warning(
                            "Proxy check failed username=%s id=%s lease_id=%s status_code=%s detail=%s",
                            account.get("username"),
                            account.get("id"),
                            lease_id,
                            account_status,
                            _truncate(detail),
                        )
                        return

            while True:
                task = await queue.lease(worker_id)
                if task is None:
                    break

                if young_daily_cap is not None and used_today >= young_daily_cap:
                    # The stage of the day is spent before this request: the task goes back, unchanged, for another
                    # account, and this account rests until the next UTC day.
                    await queue.enqueue([task])
                    young_stage_spent = True
                    break

                if global_limit is not None:
                    async with stats_lock:
                        limit_reached_before_request = len(tweets_out) >= global_limit
                    if limit_reached_before_request:
                        if stop_event is not None:
                            stop_event.set()
                        break

                task_query = task.get("query") or {}
                request_payload = dict(task_query.get("raw") or {})
                request_payload["since"] = task_query.get("since")
                request_payload["until"] = task_query.get("until")
                request_payload["_page_size"] = api_page_size
                request_payload["_leased_account"] = {
                    "id": account.get("id"),
                    "username": account.get("username"),
                    "lease_id": lease_id,
                }
                if account_session is not None:
                    request_payload["_account_session"] = account_session
                if task_query.get("cursor"):
                    request_payload["cursor"] = task_query["cursor"]
                task_max_empty_pages = self._coerce_max_empty_pages(
                    request_payload.get("max_empty_pages"),
                    default=configured_max_empty_pages,
                )
                try:
                    empty_pages_count = int(task.get("empty_pages_count", 0) or 0)
                except Exception:
                    empty_pages_count = 0
                if empty_pages_count < 0:
                    empty_pages_count = 0

                await limiter.acquire()

                try:
                    response = await _maybe_await(self.search_engine.search_tweets(request_payload))
                except Exception as exc:
                    response = {
                        "result": SearchResult(),
                        "cursor": task_query.get("cursor"),
                        "status_code": 599,
                        "headers": {},
                        "text_snippet": _truncate(str(exc)),
                    }

                raw_status_code = int((response or {}).get("status_code") or 200)
                response_headers = (response or {}).get("headers") or {}
                if response_headers:
                    last_headers = response_headers
                effective_status_code = effective_status_with_rate_limit_headers(raw_status_code, response_headers)
                # Stop a margin above zero: the remaining count can lag one request, and a 429 loses the page.
                remaining = parse_rate_limit_remaining(response_headers)
                preemptive_rate_limited = (
                    raw_status_code == 200
                    and remaining is not None
                    and remaining <= rate_limit_min_remaining
                )
                if young_window_cap is not None and raw_status_code == 200:
                    window_requests += 1
                    used_today += 1
                    # The share of the window of a young account is spent: it rests until the reset of X.
                    preemptive_rate_limited = preemptive_rate_limited or window_requests >= young_window_cap
                next_cursor = (response or {}).get("cursor")

                tweets = self._extract_tweets(response)
                tweets_count = len(tweets)

                daily_cap_reached = False
                if lease_id and hasattr(self.accounts_repo, "record_usage"):
                    has_budget = await _maybe_await(
                        self.accounts_repo.record_usage(lease_id, pages=1, tweets=tweets_count)
                    )
                    # The lease checks the daily cap only when it takes the account; a long run passed it.
                    daily_cap_reached = has_budget is False

                if preemptive_rate_limited:
                    logger.info(
                        "Search rate-limit preemptive block account=%s remaining=%s reset=%s treated_status=%s",
                        account.get("username"),
                        parse_rate_limit_remaining(response_headers),
                        parse_rate_limit_reset(response_headers),
                        effective_status_code,
                    )

                if raw_status_code == 200:
                    limit_reached = False
                    unique_added = 0
                    total_collected = 0
                    page_unique_tweets: list[Any] = []
                    async with stats_lock:
                        for tweet in tweets:
                            tweet_id = self._tweet_id(tweet)
                            if tweet_id and tweet_id in seen_tweet_ids:
                                continue
                            if tweet_id:
                                seen_tweet_ids.add(tweet_id)
                            tweets_out.append(tweet)
                            page_unique_tweets.append(tweet)
                            unique_added += 1
                        if global_limit is not None and len(tweets_out) >= global_limit:
                            limit_reached = True
                        total_collected = len(tweets_out)

                    if unique_added > 0:
                        if global_limit is not None:
                            logger.info("Collected %d / %d tweets", total_collected, global_limit)
                        else:
                            logger.info("Collected %d tweets", total_collected)

                    if page_unique_tweets and on_tweets_batch is not None:
                        try:
                            if callback_lock is None:
                                await _maybe_await(on_tweets_batch(page_unique_tweets))
                            else:
                                async with callback_lock:
                                    await _maybe_await(on_tweets_batch(page_unique_tweets))
                        except Exception as exc:
                            logger.warning(
                                "Search page streaming callback failed account=%s detail=%s",
                                account.get("username"),
                                str(exc),
                            )

                    if tweets_count == 0:
                        empty_pages_count += 1
                    else:
                        empty_pages_count = 0
                    stop_due_to_empty_pages = empty_pages_count >= task_max_empty_pages

                    logger.debug(
                        "Search page processed status=200 account=%s results=%s unique=%s empty_pages=%s/%s continue=%s",
                        account.get("username"),
                        tweets_count,
                        unique_added,
                        empty_pages_count,
                        task_max_empty_pages,
                        bool((response or {}).get("continue_with_cursor")),
                    )
                    if stop_due_to_empty_pages:
                        logger.info(
                            "Search done (no more results) account=%s",
                            account.get("username"),
                        )

                    if limit_reached and stop_event is not None:
                        stop_event.set()

                    should_continue_with_cursor = (
                        not stop_due_to_empty_pages
                        and bool((response or {}).get("continue_with_cursor"))
                        and bool(next_cursor)
                    )
                    continuation_task = None
                    if should_continue_with_cursor and not limit_reached:
                        continuation_task = self._build_continuation_task(
                            task,
                            next_cursor=str(next_cursor),
                            empty_pages_count=empty_pages_count,
                        )
                    if continuation_task is not None:
                        await queue.enqueue([continuation_task])
                        if progress is not None:
                            progress.advance(task, str(next_cursor))
                            progress.save()
                        if preemptive_rate_limited:
                            # 429 makes compute_cooldown rest the account until x-rate-limit-reset.
                            account_status = 429
                            break
                        account_status = 1
                        if daily_cap_reached:
                            logger.info("Account %s reached its daily cap; another account continues.",
                                        account.get("username"))
                            break
                        continue

                    # A full last page with no cursor means X truncated the chain while tweets remain; a
                    # genuine end gives a partial or empty last page.
                    if (
                        not stop_due_to_empty_pages
                        and not limit_reached
                        and tweets_count >= api_page_size
                    ):
                        # Compare parsed times, because the tweet time format does not sort as a string.
                        oldest_seen = None
                        oldest_dt = None
                        for _t in tweets:
                            _ts = self._tweet_time(_t)
                            _dt = parse_tweet_time(_ts) if _ts else None
                            if _dt is not None and (oldest_dt is None or _dt < oldest_dt):
                                oldest_dt = _dt
                                oldest_seen = _ts
                        subdivision_tasks = self._build_subdivision_tasks(
                            task,
                            min_interval_s=int(_cfg(self.config, "scheduler_min_interval_s", 300)),
                            max_depth=int(_cfg(self.config, "max_interval_depth", 100)),
                            oldest_seen=oldest_seen,
                        )
                        if subdivision_tasks:
                            # Each child is an open task: without it in the total, a child that never ran left
                            # the run "completed", and the run deleted its resume checkpoint.
                            async with stats_lock:
                                stats.tasks_total += len(subdivision_tasks)
                            await queue.enqueue(subdivision_tasks)
                            if progress is not None:
                                progress.add(subdivision_tasks)
                            logger.info(
                                "Interval split into %d parts after a full page with no cursor account=%s",
                                len(subdivision_tasks),
                                account.get("username"),
                            )

                    if progress is not None:
                        if limit_reached and should_continue_with_cursor:
                            # The limit stopped a chain that X would continue: a resume goes on from here.
                            progress.advance(task, str(next_cursor))
                        else:
                            progress.finish(task)
                        progress.save()
                    await queue.ack(task, stats={"pages": 1, "tweets": unique_added})
                    async with stats_lock:
                        stats.tasks_done += 1
                    if preemptive_rate_limited:
                        # 429 makes compute_cooldown rest the account until x-rate-limit-reset.
                        account_status = 429
                        break
                    account_status = 1
                    if limit_reached or daily_cap_reached:
                        break
                    continue

                status_code = int(effective_status_code)
                account_status = status_code
                await _append_error_event(
                    error_events,
                    error_lock,
                    {
                        "kind": "api_request",
                        "username": account.get("username"),
                        "account_id": account.get("id"),
                        "lease_id": lease_id,
                        "status_code": status_code,
                        "detail": _truncate((response or {}).get("text_snippet") or ""),
                    },
                )
                attempt = int(task.get("attempt", 0))
                fallback_attempts = int(task.get("fallback_attempts", 0))
                account_switches = int(task.get("account_switches", 0))

                if status_code in _AUTH_ERROR_CODES:
                    repaired = False
                    try:
                        repaired = await self._attempt_account_repair(account, status_code=status_code)
                    except Exception:
                        repaired = False
                    if repaired:
                        # Keep the account usable after repair; the current worker will still exit to
                        # allow the task retry flow to rebuild a session.
                        account_status = 1

                can_retry = attempt < max_task_attempts and fallback_attempts < max_fallback_attempts
                retry_reason = "transient_or_rate_limit"
                retry_delay = retry_base_s
                fallback_inc = 1
                account_switch_inc = 0

                if status_code in _AUTH_ERROR_CODES:
                    retry_reason = "account_auth_error"
                    account_switch_inc = 1
                    can_retry = can_retry and account_switches < max_account_switches
                elif status_code in _MOVE_TO_ANOTHER_ACCOUNT_CODES:
                    retry_reason = "account_refused"
                    account_switch_inc = 1
                    can_retry = can_retry and account_switches < max_account_switches
                elif _is_transient_status(status_code):
                    retry_delay = min(retry_max_s, retry_base_s * (2 ** min(attempt, 6)))
                else:
                    retry_reason = "fatal_error"
                    can_retry = False

                if can_retry:
                    await queue.retry(
                        task,
                        delay_s=retry_delay,
                        reason=retry_reason,
                        cursor=next_cursor,
                        last_error_code=status_code,
                        fallback_inc=fallback_inc,
                        account_switch_inc=account_switch_inc,
                    )
                    async with stats_lock:
                        stats.retries += 1
                else:
                    fail_reason = "retry_limit_exceeded" if retry_reason != "fatal_error" else "fatal_error"
                    await queue.fail(task, reason=fail_reason, last_error_code=status_code)
                    async with stats_lock:
                        stats.tasks_failed += 1

                # The account did nothing wrong, so its worker stays and takes the retry. With one account the
                # run would end here, because no other worker exists to take the task.
                if status_code == UNSIGNED_REQUEST_STATUS and can_retry:
                    continue
                # Non-success exits this account worker to allow cooldown/account-switch flow.
                break
        finally:
            if hasattr(queue, "release_worker"):
                # Leave the active set of the queue, or the other workers wait for this one for ever.
                queue.release_worker(worker_id)
            if lease_id and hasattr(self.accounts_repo, "release"):
                # A page 401/403 is not proof of a dead account; only a failed self-lookup earns the long block.
                proven_dead = False
                if account_status in (401, 403):
                    if account_session is not None and hasattr(self.search_engine, "probe_account_alive"):
                        # The 401 came from a page and the account has an authenticated session. Reuse it to
                        # test the credentials. Only a self-lookup that also fails gives the long block.
                        try:
                            alive = await self.search_engine.probe_account_alive(
                                account, session=account_session
                            )
                            proven_dead = alive is False
                        except Exception as exc:
                            logger.warning(
                                "Self-lookup probe raised for username=%s: %s", account.get("username"), exc
                            )
                            proven_dead = False
                    elif account_session is None:
                        # No session could be built from these credentials, so the account cannot work now.
                        # This is not a page error, and a probe cannot run without a session.
                        proven_dead = True
                status_value, available_til, cooldown_reason = compute_cooldown(
                    account_status,
                    last_headers,
                    self.config,
                    proven_dead=proven_dead,
                )
                if (
                    account_status in (401, 403, 404, SEARCH_REFUSED_STATUS)
                    and account_session is not None
                    and hasattr(self.search_engine, "account_state")
                ):
                    # A suspended account still answers its own profile lookup, so only verify_credentials
                    # tells it apart. It rests long, and the user learns why. Measured live on 2026-12-02: X
                    # answered the search of a suspended account with 404 and an empty body.
                    try:
                        state = await self.search_engine.account_state(account, session=account_session)
                    except Exception:
                        state = None
                    if state == "suspended":
                        suspended_s = float(_cfg(self.config, "suspended_cooldown_s", 7 * 24 * 3600))
                        status_value, available_til, cooldown_reason = 1, time.time() + suspended_s, "suspended"
                        logger.warning(
                            "X suspended the account %s: it cannot search. It rests %.0f days, then the run tries "
                            "it again. Check it at https://x.com with that account.",
                            account.get("username"),
                            suspended_s / 86400,
                        )
                if young_stage_spent and account_status in (1, 429):
                    # The pages of the day of a young account are spent; the lease does not know the stages.
                    next_utc_midnight = float((int(time.time()) // 86400 + 1) * 86400)
                    status_value = 1
                    available_til = max(float(available_til or 0.0), next_utc_midnight)
                    cooldown_reason = "young_account_daily_stage"
                release_fields = {
                    "status": status_value,
                    "available_til": available_til,
                    "cooldown_reason": cooldown_reason,
                    "last_error_code": None if account_status == 1 else account_status,
                }
                logger.debug(
                    "Account cooldown decision username=%s id=%s lease_id=%s status_code=%s next_status=%s reason=%s",
                    account.get("username"),
                    account.get("id"),
                    lease_id,
                    account_status,
                    status_value,
                    cooldown_reason,
                )
                released = await _maybe_await(
                    self.accounts_repo.release(
                        lease_id,
                        fields_to_set=release_fields,
                    )
                )
                logger.debug(
                    "Account released username=%s released=%s",
                    account.get("username"),
                    bool(released),
                )
            if account_session is not None:
                await self._close_account_session(account_session)

    @staticmethod
    def _lift_query_bounds(request: SearchRequest) -> SearchRequest:
        """Move `since:` and `until:` out of the query into the bounds of the run.

        The query builder adds no bound when the query already holds one, so with the operators inside the query
        every interval of the split sent the same window: five intervals read the same pages five times. X reads
        `until:` as exclusive, so a date becomes the start of that day, and not its end as for the `until` argument.
        """
        query = request.search_query or ""
        found: dict[str, str] = {}

        def take(match: "re.Match[str]") -> str:
            found[match.group(1).lower()] = match.group(2)
            return " "

        stripped = _IN_QUERY_BOUND.sub(take, query)
        if not found:
            return request
        updates: dict[str, Any] = {"search_query": " ".join(stripped.split()) or None}
        for key, value in found.items():
            if value.endswith("_UTC"):
                updates[key] = value
            elif "_" in value:
                updates[key] = f"{value}_UTC"
            else:
                updates[key] = f"{value}_00:00:00_UTC"
        return request.model_copy(update=updates)

    @staticmethod
    def _coerce_search_request(search_request: Any) -> SearchRequest:
        if isinstance(search_request, SearchRequest):
            return search_request
        if isinstance(search_request, dict):
            return SearchRequest.model_validate(search_request)
        return SearchRequest.model_validate(search_request)

    @staticmethod
    def _coerce_profile_timeline_request(profile_timeline_request: Any) -> ProfileTimelineRequest:
        if isinstance(profile_timeline_request, ProfileTimelineRequest):
            return profile_timeline_request
        if isinstance(profile_timeline_request, dict):
            return ProfileTimelineRequest.model_validate(profile_timeline_request)
        return ProfileTimelineRequest.model_validate(profile_timeline_request)

    @staticmethod
    def _query_hash(payload: dict[str, Any]) -> str:
        raw = json.dumps(payload or {}, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _normalize_timestamp(value: Optional[str], *, end_of_day: bool) -> Optional[str]:
        if not value:
            return None
        if isinstance(value, str):
            value = value.strip()
        try:
            parsed = datetime.strptime(value, _TS_FMT)
            return parsed.strftime(_TS_FMT)
        except Exception:
            pass
        try:
            parsed = datetime.strptime(value, _DATE_FMT)
            if end_of_day:
                parsed = parsed.replace(hour=23, minute=59, second=59)
            return parsed.strftime(_TS_FMT)
        except Exception:
            return value

    def _normalize_bounds(self, since: str, until: Optional[str]) -> tuple[str, str]:
        normalized_since = self._normalize_timestamp(since, end_of_day=False)
        normalized_until = self._normalize_timestamp(until, end_of_day=True)
        if normalized_since is None:
            raise ValueError("`since` is required for run_search")
        if normalized_until is None:
            normalized_until = datetime.utcnow().strftime(_TS_FMT)
        return normalized_since, normalized_until

    @staticmethod
    def _extract_tweets(response: Optional[dict[str, Any]]) -> list[Any]:
        if not isinstance(response, dict):
            return []
        result = response.get("result")
        if isinstance(result, SearchResult):
            return list(result.tweets or [])
        if isinstance(result, dict):
            tweets = result.get("tweets")
            if isinstance(tweets, list):
                return list(tweets)
        tweets = response.get("tweets")
        if isinstance(tweets, list):
            return list(tweets)
        return []

    @staticmethod
    def _tweet_id(tweet: Any) -> Optional[str]:
        if tweet is None:
            return None
        if isinstance(tweet, dict):
            value = tweet.get("tweet_id") or tweet.get("id")
            return str(value) if value else None
        value = getattr(tweet, "tweet_id", None)
        return str(value) if value else None

    @staticmethod
    def _tweet_time(tweet: Any) -> Optional[str]:
        if tweet is None:
            return None
        if isinstance(tweet, dict):
            value = tweet.get("timestamp") or tweet.get("created_at")
        else:
            value = getattr(tweet, "timestamp", None) or getattr(tweet, "created_at", None)
        return str(value) if value else None

    @staticmethod
    def _final_status(
        stats: RunStats,
        worker_results: list[Any],
        failure: Optional[BaseException],
        *,
        limit_reached: bool = False,
    ) -> str:
        if failure is not None:
            return "failed"
        if any(isinstance(item, BaseException) for item in worker_results):
            return "failed"
        if limit_reached:
            return "completed"
        unresolved = max(0, stats.tasks_total - stats.tasks_done - stats.tasks_failed)
        if unresolved > 0:
            return "failed"
        return "completed"

    @staticmethod
    def _normalize_global_limit(limit_value: Any) -> Optional[int]:
        if limit_value is None:
            return None
        try:
            parsed = int(limit_value)
        except Exception:
            return None
        if parsed <= 0:
            return None
        return parsed

    @staticmethod
    def _coerce_max_empty_pages(value: Any, *, default: int = 1) -> int:
        try:
            parsed = int(value)
        except Exception:
            parsed = int(default)
        return max(1, parsed)

    @staticmethod
    def _supports_kwarg(func: Any, kwarg_name: str) -> bool:
        try:
            signature = inspect.signature(func)
        except Exception:
            return False
        if kwarg_name in signature.parameters:
            return True
        for parameter in signature.parameters.values():
            if parameter.kind == inspect.Parameter.VAR_KEYWORD:
                return True
        return False

    @staticmethod
    def _is_limit_reached(global_limit: Optional[int], tweets_count: int) -> bool:
        return bool(global_limit is not None and tweets_count >= global_limit)

    @staticmethod
    def _build_continuation_task(
        task: dict[str, Any],
        *,
        next_cursor: str,
        empty_pages_count: int = 0,
    ) -> Optional[dict[str, Any]]:
        query = task.get("query") or {}
        if not isinstance(query, dict):
            return None
        current_cursor = query.get("cursor")
        normalized_next_cursor = str(next_cursor).strip()
        if not normalized_next_cursor:
            return None
        if current_cursor is not None and str(current_cursor) == normalized_next_cursor:
            return None

        cursor_history = task.get("cursor_history") or []
        seen_cursors = {str(item) for item in cursor_history if item is not None}
        if current_cursor is not None:
            seen_cursors.add(str(current_cursor))
        if normalized_next_cursor in seen_cursors:
            return None

        continuation = dict(task)
        next_query = dict(query)
        next_query["cursor"] = normalized_next_cursor
        continuation["query"] = next_query
        continuation["cursor_history"] = list(seen_cursors)
        continuation["empty_pages_count"] = max(0, int(empty_pages_count or 0))
        continuation.pop("lease_id", None)
        continuation.pop("lease_worker_id", None)
        return continuation

    @staticmethod
    def _build_subdivision_tasks(
        task: dict[str, Any],
        *,
        min_interval_s: int,
        max_depth: int,
        oldest_seen: Any = None,
    ) -> list[dict[str, Any]]:
        """Continue a truncated interval. The sort decides the method.

        A `Latest` search is newest first, so the run re-queries `[since, oldest seen]`, which holds exactly
        the missed tweets. A `Top` search is ranked, not in time order, so the run does not continue it.
        """
        depth = int(task.get("interval_depth", 0) or 0)
        if max_depth <= 0 or depth >= max_depth:
            return []
        query = task.get("query") or {}
        if not isinstance(query, dict):
            return []
        since = query.get("since")
        until = query.get("until")
        if not isinstance(since, str) or not isinstance(until, str):
            return []
        raw = query.get("raw") if isinstance(query.get("raw"), dict) else {}
        sort = str(raw.get("search_sort") or raw.get("display_type") or "Top").strip().lower()
        is_latest = sort in {"latest", "recent"}
        if not is_latest:
            # Not halving for Top, because the top tweets of a range and of each half are mostly the same
            # tweets; a measured live Top order that halved was 88% duplicate pages.
            return []
        try:
            ranges = narrow_interval(since, until, oldest_seen, min_interval_s)
            if not ranges:
                ranges = subdivide_interval(since, until, min_interval_s)
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for half_since, half_until in ranges:
            child = dict(task)
            child_query = dict(query)
            child_query["since"] = half_since
            child_query["until"] = half_until
            child_query["cursor"] = None
            child["query"] = child_query
            child["interval_depth"] = depth + 1
            child["empty_pages_count"] = 0
            child["task_id"] = str(uuid.uuid4())
            child.pop("cursor_history", None)
            child.pop("lease_id", None)
            child.pop("lease_worker_id", None)
            out.append(child)
        return out

    async def _close_account_session(self, session: Any) -> None:
        if self.account_session_builder is not None and hasattr(self.account_session_builder, "close"):
            try:
                await _maybe_await(self.account_session_builder.close(session))
                return
            except Exception:
                pass

        close_fn = getattr(session, "close", None)
        if close_fn is None:
            return
        try:
            if inspect.iscoroutinefunction(close_fn):
                await close_fn()
                return
            maybe_awaitable = close_fn()
            if inspect.isawaitable(maybe_awaitable):
                await maybe_awaitable
        except Exception:
            pass

    @staticmethod
    def _build_run_failure_summary(
        stats: RunStats,
        *,
        unresolved: int,
        error_events: list[dict[str, Any]],
    ) -> str:
        lines = [
            "Scweet run failed to make progress (0 tweets collected).",
            f"stats: tasks_total={stats.tasks_total} tasks_done={stats.tasks_done} tasks_failed={stats.tasks_failed} unresolved={unresolved} retries={stats.retries}",
        ]
        if error_events:
            lines.append("recent_errors:")
            for event in error_events[-5:]:
                kind = event.get("kind", "?")
                username = event.get("username") or "-"
                code = event.get("status_code") or "-"
                detail = event.get("detail") or event.get("reason") or ""
                lines.append(f"- {kind} account={username} status={code} detail={_truncate(detail)}")
            # A 404 without the header describes our request and never the account. The reader needs
            # the cause and the action, not a list of 404 lines.
            without_header = sum(
                1 for event in error_events if NO_SIGNATURE_DETAIL in str(event.get("detail") or "")
            )
            if without_header and without_header * 2 >= len(error_events):
                lines.append(NO_SIGNATURE_CAUSE)
        return "\n".join(lines)

    @staticmethod
    def _classify_run_failure(summary: str, *, error_events: list[dict[str, Any]]) -> RunFailed:
        lowered = summary.lower()
        diag = {"events": error_events[-10:]}

        # Proxy errors — check first (407 is also a proxy signal)
        for event in error_events:
            if str(event.get("kind") or "").startswith("proxy"):
                return ProxyError(summary, diagnostics=diag)
            if int(event.get("status_code") or 0) == 407:
                return ProxyError(summary, diagnostics=diag)
            detail = str(event.get("detail") or event.get("reason") or "").lower()
            if "proxy" in detail:
                return ProxyError(summary, diagnostics=diag)

        # Count status codes across all events to find dominant failure reason
        codes = [int(e.get("status_code") or 0) for e in error_events if e.get("status_code")]
        total = len(codes) or 1
        rate_limited = sum(1 for c in codes if c == 429)
        auth_failed = sum(1 for c in codes if c in (401, 403))
        network_failed = sum(1 for c in codes if c == 599)

        if rate_limited / total >= 0.5:
            return RateLimitError(summary, diagnostics=diag)

        if auth_failed / total >= 0.5:
            return AuthError(summary, diagnostics=diag)

        if network_failed > 0 or "timed out" in lowered:
            return NetworkError(summary, diagnostics=diag)

        return RunFailed(summary, diagnostics=diag)
