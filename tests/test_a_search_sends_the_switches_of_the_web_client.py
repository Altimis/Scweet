"""A search sends the switches of the web client of X: SearchTimeline's own list, the user's values, X's order.

Compared with a request of the web client on 2026-11-21, the search of the bundled manifest sent 36 switches where the
web client sent 42: 9 missing, 3 extra (the switches of other operations), and 5 with another value. It also lacked
the variable `withQuickPromoteEligibilityTweetFields`. The web client reads the list from main.js and the values from
the home page of the logged-in user. The two fixtures are excerpts of those two real files of X.
"""

from __future__ import annotations

import json
from pathlib import Path

from Scweet.api_engine import ApiEngine
from Scweet.manifest import ManifestModel, read_feature_switch_values, search_switches_from_x
from Scweet.models import SearchRequest

FIXTURES = Path(__file__).parent / "fixtures"
HOME = (FIXTURES / "home_feature_switches_real.txt").read_text(encoding="utf-8")
MAIN_JS = (FIXTURES / "main_js_search_timeline_real.js").read_text(encoding="utf-8")


def test_the_value_of_the_user_wins_over_the_default():
    assert read_feature_switch_values(HOME)["post_ctas_fetch_enabled"] is True


def test_the_switches_are_the_own_list_of_x_with_the_values_of_the_user():
    switches = search_switches_from_x(MAIN_JS, HOME, {})
    assert len(switches) == 42
    assert "responsive_web_graphql_skip_user_profile_image_extensions_enabled" not in switches
    assert switches["post_ctas_fetch_enabled"] is True
    assert list(switches)[0] == "rweb_video_screen_enabled", "the order of X"


def _params(manifest):
    engine = ApiEngine(config={}, accounts_repo=None, manifest_provider=None)
    request = SearchRequest(since="2026-01-01", until="2026-01-02", search_query="x")
    return engine._build_graphql_params(request, None, manifest)


def test_a_search_sends_only_its_own_switches_when_the_manifest_holds_them():
    own = search_switches_from_x(MAIN_JS, HOME, {})
    manifest = ManifestModel(
        query_ids={"search_timeline": "q"},
        endpoints={"search_timeline": "https://x.com/i/api/graphql/{query_id}/SearchTimeline"},
        features={"a_switch_of_another_operation": True, **own},
        operation_features={"search_timeline": own},
    )
    assert json.loads(_params(manifest)["features"]) == own


def test_the_variables_follow_the_web_client():
    manifest = ManifestModel(query_ids={"search_timeline": "q"},
        endpoints={"search_timeline": "https://x.com/i/api/graphql/{query_id}/SearchTimeline"}, features={})
    keys = list(json.loads(_params(manifest)["variables"]))
    assert keys[keys.index("withGrokTranslatedBio") + 1] == "withQuickPromoteEligibilityTweetFields"


def _provider(tmp_path, monkeypatch, cookies=True):
    from Scweet.manifest import ManifestProvider

    calls = []
    provider = ManifestProvider(
        str(tmp_path / "state.db"), None, 3600, auto_refresh_s=86400,
        scrape_kwargs=lambda: {"cookies": {"auth_token": "a", "ct0": "c"}} if cookies else {"proxy": None},
    )

    def fake_scrape(**kwargs):
        calls.append(kwargs)
        manifest = provider._load_local_manifest().model_dump(mode="json")
        provider.repo.set_cached("x-live-scrape", manifest, ttl_s=3600)
        return provider._load_local_manifest()

    monkeypatch.setattr(provider, "scrape_from_x_sync", fake_scrape)
    return provider, calls


def test_the_live_manifest_refreshes_itself_once_a_day(tmp_path, monkeypatch):
    import asyncio

    provider, calls = _provider(tmp_path, monkeypatch)
    asyncio.run(provider.get_manifest())
    asyncio.run(provider.get_manifest())
    assert len(calls) == 1, "one refresh when no live read exists, and none while it is fresh"
    assert calls[0]["force"] is True and calls[0]["cookies"]


def test_no_refresh_without_the_cookies_of_an_account(tmp_path, monkeypatch):
    import asyncio

    provider, calls = _provider(tmp_path, monkeypatch, cookies=False)
    asyncio.run(provider.get_manifest())
    assert calls == []
