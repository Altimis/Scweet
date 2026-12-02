"""An account sends its API calls as the web client of X does, and keeps one exit IP for its calls and page loads.

Measured 2026-12-01 with a local echo server: every API call carried the headers of a page load of Chrome
(`sec-fetch-mode: navigate`, `sec-fetch-dest: document`, `upgrade-insecure-requests`, an HTML `accept`), the language
`en` also for an account whose `lang` cookie says `pt`, and the referer of the home page for a search. A `{session}`
proxy gave the account a new random token at each session build, and the page load of x.com for the transaction id
left through the global proxy with the token `manifest`: one session at two or more IPs.
"""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from Scweet.account_session import AccountSessionBuilder, chrome_accept_language, fill_proxy_session_placeholder
from Scweet.api_engine import ApiEngine
from Scweet.transaction import TransactionIdProvider

curl_cffi = pytest.importorskip("curl_cffi")


@pytest.fixture()
def echo():
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", seen
    server.shutdown()


def _headers_of_one_call(url, cookies):
    account = {"username": "u", "auth_token": "a" * 40, "csrf": "c" * 32, "cookies": dict(cookies, ct0="c" * 32)}

    async def call():
        # Inside the loop, as in a run: curl_cffi 0.13 (Python 3.9) builds an AsyncSession only in a running loop.
        session, _meta = AccountSessionBuilder(impersonate="chrome").build(account)
        await session.get(f"{url}/i/api/graphql/q/SearchTimeline")
        await session.close()

    asyncio.run(call())


def test_an_api_call_is_a_fetch_and_not_a_page_load(echo):
    url, seen = echo
    _headers_of_one_call(url, {"lang": "en"})
    headers = seen[0]
    assert headers["accept"] == "*/*"
    assert headers["sec-fetch-mode"] == "cors"
    assert headers["sec-fetch-dest"] == "empty"
    assert headers["sec-fetch-site"] == "same-origin"
    assert headers["content-type"] == "application/json"
    assert "upgrade-insecure-requests" not in headers
    assert "sec-fetch-user" not in headers
    # The identity of the browser stays the one that curl_cffi sends with its TLS handshake.
    assert "Chrome/" in headers["user-agent"]


def test_an_api_call_speaks_the_language_of_the_account(echo):
    url, seen = echo
    _headers_of_one_call(url, {"lang": "pt"})
    assert seen[0]["x-twitter-client-language"] == "pt"
    assert seen[0]["accept-language"] == "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7"


def test_chrome_lowers_q_by_one_tenth_for_each_tag():
    assert chrome_accept_language("en") == "en-US,en;q=0.9"
    assert chrome_accept_language("fr") == "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7"


def test_a_search_comes_from_its_search_page():
    params = {"variables": json.dumps({"rawQuery": "bitcoin lang:en", "product": "Latest"})}
    assert ApiEngine._search_page_url(params) == "https://x.com/search?q=bitcoin%20lang%3Aen&src=typed_query&f=live"
    params = {"variables": json.dumps({"rawQuery": "bitcoin", "product": "Top"})}
    assert ApiEngine._search_page_url(params) == "https://x.com/search?q=bitcoin&src=typed_query"


PROXY = "http://login-session-{session}:pw@proxy.example:8000"


def test_one_account_keeps_one_token_until_its_exit_fails():
    first = fill_proxy_session_placeholder(PROXY, {"username": "carol"})
    again = fill_proxy_session_placeholder(PROXY, {"username": "carol"})
    moved = fill_proxy_session_placeholder(PROXY, {"username": "carol"}, new_exit=True)
    after = fill_proxy_session_placeholder(PROXY, {"username": "carol"})
    assert first == again
    assert moved != first
    assert after == moved, "after a move, the account keeps its new exit"


def test_the_page_load_leaves_from_the_proxy_and_token_of_its_account():
    own_proxy = "http://own-{session}:pw@own.example:9000"
    provider = TransactionIdProvider(
        proxy="http://global-{session}:pw@global.example:8000",
        cookie_sets=[{"username": "dave", "cookies": {"auth_token": "a", "ct0": "c"}, "proxy": own_proxy}],
        session_factory=lambda: None,
    )
    provider._ensure_dependencies = lambda: True
    provider._build_with_current_cookies()

    expected = fill_proxy_session_placeholder(own_proxy, {"username": "dave"})
    assert provider._http_proxies == {"http": expected, "https": expected}


def test_the_engine_sends_the_search_page_as_the_referer():
    sent = {}

    class _Session:
        proxies, cookies, headers = {}, {}, {}

        async def get(self, url, **kwargs):
            sent.update(kwargs.get("headers") or {})

            class _R:
                status_code, headers, text = 200, {}, "{}"

                def json(self):
                    return {}

            return _R()

        async def close(self):
            pass

    class _Provider:
        enabled = True

        def generate(self, *, method, path):
            return "txid"

        def refresh(self):
            return True

    session = _Session()
    engine = ApiEngine(config={}, accounts_repo=None, manifest_provider=None,
                       session_factory=lambda: session, transaction_id_provider=_Provider())
    asyncio.run(engine._graphql_get(url="https://x.com/i/api/graphql/q/SearchTimeline", params={}, timeout_s=5,
                                    session=session, referer="https://x.com/search?q=x&src=typed_query&f=live"))
    assert sent["Referer"] == "https://x.com/search?q=x&src=typed_query&f=live"
