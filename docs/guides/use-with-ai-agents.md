---
title: Use Scweet with AI agents (MCP, LangChain, CrewAI)
description: Give an AI agent live X (Twitter) data. Connect the hosted Scweet scraper to Claude, Cursor or VS Code through MCP, or call it from LangChain and CrewAI, with no X account.
---

# Use Scweet with AI agents (MCP, LangChain, CrewAI)

An AI agent can read live X (Twitter) data in two ways:

- **The hosted scraper as a tool.** The agent calls the hosted Scweet through MCP or a framework tool. You need no
  X account, no cookies and no proxies. Each run uses your Apify account.
- **The library inside your own tool.** Your code calls the Python library with your own X accounts.

The hosted scraper reads tweets and posts from X search (by keyword, hashtag, user or date), the tweets of a profile,
the replies to a tweet, and follower and following lists.

## Connect the hosted scraper through MCP

The Apify MCP server exposes one tool for the scraper at this address:

```text
https://mcp.apify.com/?tools=altimis/scweet
```

At the first connection, your browser opens so you sign in to Apify and approve the access. No token goes into the
configuration.

**Claude Desktop and claude.ai:** open *Settings > Connectors*, select *Add custom connector*, and paste the address.

**Cursor** (`~/.cursor/mcp.json`) and other clients with the `mcpServers` form:

```json
{
  "mcpServers": {
    "scweet": {
      "url": "https://mcp.apify.com/?tools=altimis/scweet"
    }
  }
}
```

**VS Code** (`.vscode/mcp.json`):

```json
{
  "servers": {
    "scweet": {
      "type": "http",
      "url": "https://mcp.apify.com/?tools=altimis/scweet"
    }
  }
}
```

A client with no sign-in flow takes the header `"Authorization": "Bearer <APIFY_TOKEN>"` with your
[Apify API token](https://console.apify.com/settings/integrations). Then ask the agent, for example: *"Get the 200
latest posts about bitcoin in English from the last day."*

## Call the hosted scraper from LangChain

```bash
pip install langchain-apify
```

```python
import os

from langchain_apify import ApifyActorsTool

os.environ["APIFY_TOKEN"] = "YOUR_APIFY_TOKEN"

tweets = ApifyActorsTool("altimis/scweet", mark_output_untrusted=False)
rows = tweets.invoke({"run_input": {
    "scrape": "tweets",
    "search_terms": ["bitcoin lang:en"],
    "search_sort": "Latest",
    "max_items": 200,
}})
print(len(rows), rows[0]["text"])
```

Give `tweets` to an agent as one tool in its list. The tool reads the input form of the scraper, so the agent fills
the fields: `search_terms` for a search, `urls` for profiles or tweets, `scrape: "followers"` for a follower list.

## Call the hosted scraper from CrewAI

```bash
pip install 'crewai[tools]'
```

```python
from crewai_tools import ApifyActorsTool

tweets = ApifyActorsTool(actor_name="altimis/scweet")
```

Give `tweets` to an `Agent` in its `tools` list. The tool reads `APIFY_API_TOKEN` from the environment.

## Use the library inside your own tool

When you run your own X accounts, wrap a library call in a tool of your framework:

```python
from langchain_core.tools import tool
from Scweet import Scweet

s = Scweet(auth_token="YOUR_AUTH_TOKEN")


@tool
def search_x(query: str, limit: int = 100) -> list[dict]:
    """Search X (Twitter) and return the tweets: text, author, time and counts."""
    return s.search(query, limit=limit)
```

The [first guide](scrape-tweets-without-api.md) shows how to get the `auth_token`, and the
[reference](../documentation.md) lists every method and every field of a row.

## Which one to choose

| | Hosted scraper | Library |
|---|---|---|
| X accounts and proxies | None | Your own |
| Set-up | One address or one tool | Install, accounts, proxies |
| Cost | Pay for each result ([pricing](https://apify.com/altimis/scweet?fpr=a40q9&fp_sid=docs-agents)) | Your accounts and proxies |
| Best for | Agents, schedules, no maintenance | Full control inside your own infrastructure |
