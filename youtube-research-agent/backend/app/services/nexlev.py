"""NexLev as a video source: its live YouTube search and its viral-outlier
search find videos without spending any YouTube Data API quota.

NexLev is reached through its remote MCP server (JSON-RPC over HTTP), with
the account's own key:

    NEXLEV_MCP_URL   the connector address shown in the NexLev account
    NEXLEV_API_KEY   sent as "Authorization: Bearer <key>"

Only read-only search tools are called.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

import httpx

from app.services.youtube import VideoInfo

log = logging.getLogger(__name__)

VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


class NexLevError(Exception):
    pass


class NexLevPlanError(NexLevError):
    """The tool is not on the account's NexLev plan."""


class NexLevSource(Protocol):
    def search(self, query: str, max_results: int, recent: bool) -> list[VideoInfo]: ...

    def outliers(self, topic: str, max_results: int) -> list[VideoInfo]: ...


def parse_clock(text: str | None) -> int | None:
    """'45:01' or '1:38:06' -> seconds."""
    if not text or not re.fullmatch(r"\d+(:\d{1,2}){1,2}", text.strip()):
        return None
    total = 0
    for part in text.strip().split(":"):
        total = total * 60 + int(part)
    return total


def _int(value: Any) -> int | None:
    try:
        return int(str(value).replace(",", "").split()[0])
    except (TypeError, ValueError, IndexError):
        return None


def _payload(result: dict) -> dict:
    """The JSON document inside a tool result (some tools put a one-line
    summary first, then the JSON)."""
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    for block in result.get("content", []):
        text = block.get("text") if isinstance(block, dict) else None
        if not text:
            continue
        start = text.find("{")
        while start != -1:
            try:
                doc, _ = json.JSONDecoder().raw_decode(text[start:])
                if isinstance(doc, dict):
                    return doc
            except ValueError:
                pass
            start = text.find("{", start + 1)
    return {}


def videos_from_search(doc: dict) -> list[VideoInfo]:
    out = []
    for r in doc.get("results", []):
        vid = r.get("videoId") or ""
        if r.get("type", "video") != "video" or not VIDEO_ID.match(vid) or r.get("isLive"):
            continue
        out.append(VideoInfo(
            video_id=vid, title=r.get("title") or "", channel_id=r.get("channelId") if r.get("channelId") != "N/A" else None,
            channel_title=r.get("channelTitle"), description=r.get("description") or "",
            duration_seconds=parse_clock(r.get("duration")), view_count=_int(r.get("viewCount")),
        ))
    return out


def videos_from_outliers(doc: dict) -> list[VideoInfo]:
    out = []
    for r in doc.get("videos", []):
        vid = r.get("videoId") or ""
        if not VIDEO_ID.match(vid):
            continue
        published = None
        if r.get("videoPublishedAt"):
            try:
                published = datetime.fromisoformat(r["videoPublishedAt"].replace("Z", "+00:00"))
            except ValueError:
                published = None
        lang = (r.get("language") or "").lower()
        out.append(VideoInfo(
            video_id=vid, title=r.get("videoTitle") or "", channel_id=r.get("ytChannelId"),
            channel_title=r.get("channelTitle"), duration_seconds=_int(r.get("videoLengthSeconds")),
            view_count=_int(r.get("videoViews")), published_at=published, thumbnail_url=r.get("videoThumbnail"),
            language="en" if lang == "english" else (lang[:16] or None),
            description=f"NexLev outlier score {r.get('outlierScore')} (views vs the channel's average); "
                        f"channel {r.get('channelSubCount')} subscribers",
        ))
    return out


@dataclass
class NexLevMCP:
    """Minimal MCP client (streamable HTTP) for NexLev's search tools."""

    url: str
    api_key: str
    timeout: float = 90.0
    transport: httpx.BaseTransport | None = field(default=None, repr=False)  # tests
    calls: int = 0
    _session_id: str | None = field(default=None, repr=False)
    _next_id: int = field(default=1, repr=False)

    def _post(self, client: httpx.Client, message: dict) -> dict | None:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": "2025-06-18",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        r = client.post(self.url, json=message, headers=headers)
        if r.status_code in (401, 403):
            raise NexLevError(f"NexLev refused the key ({r.status_code}); check NEXLEV_API_KEY")
        if r.status_code >= 400:
            raise NexLevError(f"NexLev answered {r.status_code}: {r.text[:200]}")
        self._session_id = r.headers.get("Mcp-Session-Id", self._session_id)
        if "id" not in message or not r.content:
            return None
        if r.headers.get("content-type", "").startswith("text/event-stream"):
            for line in r.text.splitlines():
                if line.startswith("data:"):
                    data = json.loads(line[5:].strip() or "{}")
                    if data.get("id") == message["id"]:
                        return data
            raise NexLevError("NexLev sent no answer")
        return r.json()

    def _rpc(self, client: httpx.Client, method: str, params: dict) -> dict:
        message = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}
        self._next_id += 1
        data = self._post(client, message) or {}
        if "error" in data:
            raise NexLevError(f"NexLev {method}: {data['error'].get('message', data['error'])}")
        return data.get("result", {})

    def call_tool(self, name: str, arguments: dict) -> dict:
        with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
            if self._session_id is None:
                self._rpc(client, "initialize", {
                    "protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "youtube-research-agent", "version": "1.0"},
                })
                self._post(client, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            try:
                result = self._rpc(client, "tools/call", {"name": name, "arguments": arguments})
            except NexLevError:
                self._session_id = None  # the server may have dropped the session: start a new one next time
                raise
        self.calls += 1
        if result.get("isError"):
            text = " ".join(b.get("text", "") for b in result.get("content", []) if isinstance(b, dict))
            if "not available on your current plan" in text or "ACCESS DENIED" in text:
                raise NexLevPlanError(text.strip()[:200])
            raise NexLevError(text.strip()[:300] or f"NexLev {name} failed")
        return _payload(result)

    def search(self, query: str, max_results: int, recent: bool) -> list[VideoInfo]:
        args: dict[str, Any] = {"query": query, "type": "video", "sort_by": "views" if recent else "relevance"}
        if recent:
            args["upload_date"] = "month"
        return videos_from_search(self.call_tool("youtube_search", args))[:max_results]

    def outliers(self, topic: str, max_results: int) -> list[VideoInfo]:
        since = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d")
        doc = self.call_tool("faceless_outliers_videos", {
            "query": topic[:300], "videoType": "long", "minOutlierScore": 3, "minUploadDate": since,
            "limit": max(1, min(max_results, 50)),
        })
        return videos_from_outliers(doc)
