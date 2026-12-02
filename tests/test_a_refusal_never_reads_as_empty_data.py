"""A method raises when X refused and no row came, so a refusal never reads as "this profile has no followers".

Before, `get_followers`, `get_profile_tweets`, `get_profile_media`, `get_user_info`, `get_tweet_replies`,
`get_reposters` and `search_users` returned `[]` when every account rested or X refused, while `search` raised. A
user cannot tell that `[]` from an empty list of followers. A status of 200 with no row stays `[]`: that is real data.
"""

from __future__ import annotations

import asyncio

import pytest

from Scweet import Scweet, ScweetConfig
from Scweet.exceptions import AccountPoolExhausted, EngineError
from Scweet.models import SearchResult


class _Runner:
    def __init__(self, response):
        self.response = response

    async def run_follows(self, request, on_follows_page=None, *, keep_follows=True):
        return dict(self.response, follows=[])

    async def run_profile_tweets(self, request, on_tweets_page=None, *, keep_tweets=True):
        return dict(self.response, result=SearchResult())

    async def run_tweet_replies(self, request):
        return dict(self.response, items=[])


def _client(tmp_path, response):
    client = Scweet(db_path=str(tmp_path / "state.db"), config=ScweetConfig(save_dir=str(tmp_path)), provision=False)
    client._runner = _Runner(response)
    return client


@pytest.mark.parametrize("call", [
    lambda c: c.get_followers(["nasa"]),
    lambda c: c.get_following(["nasa"]),
    lambda c: c.get_profile_tweets(["nasa"]),
    lambda c: c.get_profile_media(["nasa"]),
    lambda c: c.get_tweet_replies("1"),
    lambda c: list(c.iter_followers(["nasa"])),
    lambda c: list(c.iter_profile_tweets(["nasa"])),
])
def test_a_refusal_raises(tmp_path, call):
    with pytest.raises(EngineError, match="HTTP 429"):
        call(_client(tmp_path, {"status_code": 429}))


@pytest.mark.parametrize("call", [
    lambda c: c.get_followers(["nasa"]),
    lambda c: c.get_profile_tweets(["nasa"]),
    lambda c: list(c.iter_followers(["nasa"])),
])
def test_no_usable_account_names_the_pool(tmp_path, call):
    with pytest.raises(AccountPoolExhausted, match="No account could serve"):
        call(_client(tmp_path, {"status_code": 503, "detail": "No eligible account available"}))


@pytest.mark.parametrize("call", [
    lambda c: c.get_followers(["nasa"]),
    lambda c: c.get_profile_tweets(["nasa"]),
    lambda c: c.get_tweet_replies("1"),
    lambda c: list(c.iter_profile_tweets(["nasa"])),
])
def test_an_empty_answer_of_x_stays_an_empty_list(tmp_path, call):
    assert call(_client(tmp_path, {"status_code": 200})) == []
