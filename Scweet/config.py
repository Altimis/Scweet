from __future__ import annotations

import json
from enum import Enum
from typing import Any, Optional, Union

from pydantic import BaseModel, Field, field_validator


class ApiHttpMode(str, Enum):
    AUTO = "auto"
    ASYNC = "async"
    SYNC = "sync"


class ScweetConfig(BaseModel):
    # Core
    db_path: str = "scweet_state.db"
    proxy: Optional[Union[dict[str, Any], str]] = None
    concurrency: int = Field(default=5, ge=1)

    # Output
    save_dir: str = "outputs"
    save_format: str = "csv"  # "csv" | "json" | "both"
    # The pages that an iter_* method holds between the run and the consumer. When the consumer is slower, the
    # run waits, so a consumer that stops early spends at most this many pages and one in flight per account.
    stream_buffer_pages: int = Field(default=2, ge=1)

    # HTTP tuning
    api_http_mode: ApiHttpMode = ApiHttpMode.AUTO
    # "chrome" follows the newest Chrome fingerprint that the installed curl_cffi supports, so the TLS
    # fingerprint does not age while the cookies stay current.
    api_http_impersonate: Optional[str] = "chrome"
    api_user_agent: Optional[str] = None

    # Rate limiting
    daily_requests_limit: int = Field(default=300, ge=1)
    daily_tweets_limit: int = Field(default=6000, ge=1)
    # The count of empty pages in a row that ends a chain. Not 1, because X sends a stray empty page
    # mid-chain while results remain, and 1 loses the rest.
    max_empty_pages: int = Field(default=3, ge=1)
    api_page_size: int = Field(default=20, ge=1, le=100)
    # X counts requests per account per window; measured 2026-08-31: 50 allowed, request 51 gave 429.
    window_request_limit: int = Field(default=50, ge=1)
    rate_limit_window_s: float = Field(default=900.0, gt=0.0)
    # A floor between two requests of one account, so a burst does not arrive at wire speed. X counts the
    # window total, so the floor costs little; 0 removes it.
    min_delay_s: float = Field(default=1.0, ge=0.0)
    # Hand off when x-rate-limit-remaining falls to this value. Not 0, because the header can lag one
    # request behind X, and a 429 loses the page.
    rate_limit_min_remaining: int = Field(default=2, ge=0)
    # The graph endpoint allows 50 requests in a window, and X restricts an account there more easily than
    # at a search (measured 2026-09-07), so the followers paths keep a margin of 5.
    relationship_window_request_limit: int = Field(default=45, ge=1)
    # X allows 150 profile requests (user lookups and timelines) in a window for each account, measured
    # 2026-09-07. The user-info and timeline paths keep a margin of 5.
    profile_window_request_limit: int = Field(default=145, ge=1)

    # Advanced
    enable_wal: bool = True
    busy_timeout_ms: int = Field(default=5000, ge=0)
    # Turn off "Hide sensitive content" in the search settings of each account before its first search. A search
    # with the filter on returned 15 posts where it returned 40 without it (2 pages, measured 2026-11-17). It writes
    # a setting of the account, so it is off unless the user turns it on.
    show_sensitive_content: bool = False
    # Ramp the search of a young account: the age counts from the first use by Scweet. Each stage is (age in hours,
    # pages a day, share of the window, seconds between two requests). A new X session that searches in bursts on
    # its first day risks a suspension. These are starting values, not a measurement, and an old account that Scweet
    # uses for the first time also ramps, so the ramp is off unless the user turns it on.
    young_account_ramp: bool = False
    young_account_ramp_stages: list[tuple[float, int, float, float]] = [
        (24, 20, 0.10, 2.5), (48, 40, 0.10, 2.5), (72, 60, 0.15, 2.0), (96, 100, 0.20, 2.0),
        (120, 150, 0.25, 1.5), (168, 200, 0.30, 1.5), (240, 300, 0.40, 1.5), (336, 450, 0.60, 1.0),
    ]
    # How long a search waits for an account to return when every account rests and tasks remain. X allows 50
    # searches in 15 minutes for each account, so a window resets within 900s; 0 ends the run at the first window.
    run_wait_max_s: float = Field(default=1200.0, ge=0.0)
    lease_ttl_s: int = Field(default=120, ge=1)
    lease_heartbeat_s: float = Field(default=30.0, ge=0.0)
    cooldown_default_s: float = Field(default=120.0, ge=0.0)
    transient_cooldown_s: float = Field(default=120.0, ge=0.0)
    auth_cooldown_s: float = Field(default=30 * 24 * 60 * 60, ge=0.0)
    # X refused every search of the account with HTTP 200 and no timeline. The rest is long, because a refusal
    # repeats for each query of that account.
    search_refused_cooldown_s: float = Field(default=6 * 3600, ge=0.0)
    # X suspended the account (verify_credentials says so). It rests long, and it still returns after this time,
    # because X restores some accounts.
    suspended_cooldown_s: float = Field(default=7 * 24 * 3600, ge=0.0)
    # A locked account needs the user at x.com/account/access; the account retries each hour until then.
    locked_cooldown_s: float = Field(default=3600.0, ge=0.0)
    cooldown_jitter_s: float = Field(default=10.0, ge=0.0)
    # Deprecated. The limiter paces to `window_request_limit` over `rate_limit_window_s`, not to a per-minute
    # rate. This field stays so an old configuration still loads, and the limiter no longer reads it.
    requests_per_min: int = Field(default=30, ge=1)
    task_retry_base_s: int = Field(default=1, ge=0)
    task_retry_max_s: int = Field(default=30, ge=0)
    max_task_attempts: int = Field(default=3, ge=1)
    max_fallback_attempts: int = Field(default=3, ge=1)
    max_account_switches: int = Field(default=2, ge=0)
    scheduler_min_interval_s: int = Field(default=300, ge=1)
    n_splits: int = Field(default=5, ge=1)
    # A backstop on the continuation of a truncated interval; the interval floor and the result limit are the
    # real bounds. Not a low value, because 6 filled only 17% of a live 20,000-tweet order. 0 turns it off.
    max_interval_depth: int = Field(default=100, ge=0)
    # Wait this long for a cooldown to expire before AccountPoolExhausted; 0 fails at once.
    pool_wait_max_s: float = Field(default=120.0, ge=0.0)
    pool_wait_poll_s: float = Field(default=5.0, gt=0.0)
    priority: int = 1
    proxy_check_on_lease: bool = True
    proxy_check_url: str = "https://x.com/robots.txt"
    proxy_check_timeout_s: float = Field(default=10.0, ge=0.0)
    profile_timeline_allow_anonymous: bool = False

    # X accepts at most 50 tweet ids in one TweetResultsByRestIds request (verified live 2026-09-13).
    tweet_lookup_batch_size: int = Field(default=50, ge=1, le=50)
    # X accepts at most 100 user ids in one UsersByRestIds request (verified live 2026-09-13).
    user_lookup_batch_size: int = Field(default=100, ge=1, le=100)
    # The count of trend rows that one ExplorePage request asks for.
    trending_count: int = Field(default=20, ge=1)

    # The transaction id. X answers 404 for a GraphQL request without the
    # x-client-transaction-id header, and that 404 describes the request, never
    # the account. The build needs a live page of X, so it retries.
    transaction_init_attempts: int = Field(default=3, ge=1)
    transaction_init_backoff_s: float = Field(default=1.5, ge=0.0)
    # A 404 rebuilds the id and retries once on the same account before any cooldown.
    request_404_retries: int = Field(default=1, ge=0)
    # With `{session}` in the proxy URL, a request that fails in the network retries on the same account from
    # a new exit IP, because a dead exit stays dead for its session. A URL without `{session}` never retries.
    network_error_retries: int = Field(default=2, ge=0)

    # Manifest: the GraphQL query ids. X rotates them, and a stale id answers 404.
    manifest_url: Optional[str] = None
    manifest_ttl_s: int = Field(default=3600, ge=1)
    manifest_update_on_init: bool = False
    # Read fresh query ids from the bundle of X at startup. Or call refresh_manifest() at any time.
    manifest_scrape_on_init: bool = False
    # Read the query ids and the search switches from X again when the last live read is older than this. The web
    # client takes both from X each day; the bundled manifest differs from it. 0 turns the refresh off.
    manifest_auto_refresh_s: float = Field(default=86400.0, ge=0.0)

    @field_validator("api_http_mode", mode="before")
    @classmethod
    def _normalize_http_mode(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.lower()
        return value

    @field_validator("api_http_impersonate", mode="before")
    @classmethod
    def _normalize_http_impersonate(cls, value: Any) -> Any:
        if value is None:
            return None
        text = str(value).strip()
        return text if text else None

    @field_validator("proxy", mode="before")
    @classmethod
    def _normalize_proxy(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return None
            if stripped.startswith("{") or stripped.startswith("[") or stripped.startswith('"'):
                try:
                    decoded = json.loads(stripped)
                except Exception:
                    return stripped
                return decoded
            return stripped
        return value

    @field_validator("proxy", mode="after")
    @classmethod
    def _validate_proxy(cls, value: Any) -> Any:
        if value is None:
            return None
        from .http_utils import normalize_http_proxies

        proxies = normalize_http_proxies(value)
        if proxies is None:
            raise ValueError(
                "Invalid proxy format. Expected one of: "
                "URL string ('http://host:port' or 'host:port'), "
                "dict with {'http': '...', 'https': '...'}, "
                "or dict with {'host': '...', 'port': 8080, optional 'scheme', 'username', 'password'}."
            )
        return value
