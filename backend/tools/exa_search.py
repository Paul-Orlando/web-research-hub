import json
import os
from typing import Optional

import httpx

MCP_SERVER_URL = os.getenv("MCP_SERVER_URL")
MCP_API_KEY = os.getenv("MCP_API_KEY")

_FALLBACK = lambda query: {
    "query": query,
    "search_result": "No results were found for this search query within the specified date range.",
    "source": "",
    "publish_date": "",
    "title": "",
}


class SearchFailed(Exception):
    """web_search could not run (MCP rate limit, auth, network, bad reply).

    Distinct from a search that ran and found nothing, which still returns
    the fallback entry. status is the MCP HTTP status, or None if no reply.
    """

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def _log_status(step: str, response: httpx.Response) -> None:
    print(f"[mcp] {step} -> HTTP {response.status_code}", flush=True)


def _check(step: str, response: httpx.Response) -> None:
    _log_status(step, response)
    if response.is_error:
        raise SearchFailed(f"MCP {step} returned HTTP {response.status_code}", response.status_code)


async def exa_search(
    query: str,
    start_date: Optional[str],
    end_date: Optional[str],
    num_results: int = 4,
) -> list[dict]:
    """Search via the MCP server's web_search tool.

    Returns the fallback entry when the search ran but found nothing, and
    raises SearchFailed when it could not run, so a failed search never
    reaches the summarizer as an empty result.
    """
    # Only include date args when they have values — passing null
    # causes the MCP server to apply its own default date range.
    arguments: dict = {"query": query, "num_results": num_results}
    if start_date:
        arguments["start_date"] = start_date
    if end_date:
        arguments["end_date"] = end_date

    payload = {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "id": 1,
        "params": {
            "name": "web_search",
            "arguments": arguments,
        },
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "X-API-Key": MCP_API_KEY,
    }

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            init_response = await client.post(
                f"{MCP_SERVER_URL}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "method": "initialize",
                    "id": 0,
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "web-research-hub", "version": "1.0"},
                    },
                },
                headers=headers,
            )
            _check("initialize", init_response)
            session_id = init_response.headers.get("mcp-session-id")

            tool_headers = dict(headers)
            if session_id:
                tool_headers["mcp-session-id"] = session_id

            response = await client.post(f"{MCP_SERVER_URL}/mcp", json=payload, headers=tool_headers)
            _check("web_search", response)
            response_text = response.text
    except httpx.HTTPError as exc:
        print(f"[mcp] request failed: {type(exc).__name__}: {exc}", flush=True)
        raise SearchFailed(f"MCP request failed: {type(exc).__name__}") from exc

    try:
        # MCP Streamable HTTP responds with SSE: lines like "data: {...}"
        data = None
        for line in response_text.splitlines():
            if line.startswith("data: "):
                data = json.loads(line[6:])
                break
        if data is None:
            data = json.loads(response_text)

        if data.get("error"):
            raise SearchFailed(f"MCP web_search error: {data['error']}")
        result = data["result"]
        if result.get("isError"):
            raise SearchFailed(f"MCP web_search tool error: {result['content'][0]['text'][:200]}")

        # MCP returns result.content[0].text as a JSON string
        parsed = json.loads(result["content"][0]["text"])
    except SearchFailed as exc:
        print(f"[mcp] {exc}", flush=True)
        raise
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        print(f"[mcp] unreadable web_search reply: {type(exc).__name__}: {exc}", flush=True)
        raise SearchFailed("MCP web_search reply could not be read") from exc

    # Handle both {"results": [...]} and [...] top-level shapes
    if isinstance(parsed, list):
        results = parsed
    else:
        # The tool reports its own failures (e.g. Exa down) as an error field
        # next to an empty list rather than raising.
        if parsed.get("error") and not parsed.get("results"):
            print(f"[mcp] web_search reported an error: {str(parsed['error'])[:200]}", flush=True)
            raise SearchFailed("web_search reported an error")
        results = parsed.get("results", [])

    if not results:
        return [_FALLBACK(query)]

    return [
        {
            "query": query,
            "search_result": r.get("summary") or r.get("text") or "",
            "source": r.get("url") or "",
            # MCP server returns "published_date" (not "publishedDate")
            "publish_date": r.get("published_date") or r.get("publishedDate") or r.get("publish_date") or "",
            "title": r.get("title") or "",
        }
        for r in results
    ]
