"""An ad is never a row.

X puts a promoted tweet inside a module of replies. The parser of the conversation kept them: 5 of the 42 rows that
it read from `fixtures/tweet_detail_page.json`, a real capture, were ads. A promoted item carries `promotedMetadata`
in its `itemContent`.
"""

from __future__ import annotations

import json
from pathlib import Path

from Scweet.api_engine import ApiEngine

PAGE = json.loads((Path(__file__).parent / "fixtures" / "tweet_detail_page.json").read_text(encoding="utf-8"))


def _promoted_ids(node, out):
    if isinstance(node, dict):
        content = node.get("itemContent")
        if isinstance(content, dict) and content.get("promotedMetadata"):
            result = (content.get("tweet_results") or {}).get("result") or {}
            rest_id = result.get("rest_id") or (result.get("tweet") or {}).get("rest_id")
            if rest_id:
                out.add(str(rest_id))
        for value in node.values():
            _promoted_ids(value, out)
    elif isinstance(node, list):
        for value in node:
            _promoted_ids(value, out)
    return out


def test_the_replies_of_a_tweet_hold_no_ad():
    engine = ApiEngine(config={}, accounts_repo=None, manifest_provider=None)
    rows, _cursor = engine._extract_conversation_tweets_and_cursor(PAGE, focal_tweet_id="")
    ads = _promoted_ids(PAGE, set())

    assert len(ads) == 5
    assert not ads & {str(r.tweet_id) for r in rows}
    assert len(rows) == 37
