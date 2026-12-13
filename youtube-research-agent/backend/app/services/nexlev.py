"""NexLev as a video source, through the NexLev REST API
(https://docs.nexlev.io/docs/api/quickstart). Finding videos this way spends
NexLev quota (1 per request) and no YouTube Data API quota.

    NEXLEV_API_KEY   from the NexLev dashboard: Nexlev API -> Create API Key
                     (the API needs NexLev Pro or the n8n Pro package)

Two read-only operations are used:
- GET /api/external/youtube/search      live YouTube search (20 requests a minute)
- GET /api/external/channels/outliers   a channel's videos that beat its average
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

import httpx

from app.services.youtube import VideoInfo

log = logging.getLogger(__name__)

BASE_URL = "https://prod.dashboard.nexlev.io"
VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


class NexLevError(Exception):
    pass


class NexLevQuotaError(NexLevError):
    """NexLev quota used up, or the per-minute limit hit (429)."""


class NexLevSource(Protocol):
    def search(self, query: str, max_results: int, recent: bool) -> list[VideoInfo]: ...

    def channel_outliers(self, channel_id: str, max_results: int) -> list[VideoInfo]: ...


def parse_clock(text: str | None) -> int | None:
    """'45:01' or '1:38:06' -> seconds."""
    if not text or not re.fullmatch(r"\d+(:\d{1,2}){1,2}", text.strip()):
        return None
    total = 0
    for part in text.strip().split(":"):
        total = total * 60 + int(part)
    return total


def _int(value: Any) -> int | None:
    """'292349', '13,941,263 views' -> int."""
    m = re.match(r"\s*([\d,]+)", str(value or ""))
    return int(m.group(1).replace(",", "")) if m else None


def _date(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


def _thumb(value: Any) -> str | None:
    return value[0].get("url") if isinstance(value, list) and value and isinstance(value[0], dict) else None


def videos_from_search(doc: dict) -> list[VideoInfo]:
    out = []
    for r in doc.get("results", []):
        vid = r.get("videoId") or ""
        if r.get("type", "video") != "video" or not VIDEO_ID.match(vid) or r.get("isLive"):
            continue
        out.append(VideoInfo(
            video_id=vid, title=r.get("title") or "",
            channel_id=r.get("channelId") if r.get("channelId") not in (None, "", "N/A") else None,
            channel_title=r.get("channelTitle"), description=r.get("description") or "",
            duration_seconds=parse_clock(r.get("duration")), view_count=_int(r.get("viewCount")),
            thumbnail_url=_thumb(r.get("thumbnail")),
        ))
    return out


def videos_from_outliers(doc: dict) -> list[VideoInfo]:
    info = doc.get("channelInfo") or {}
    out = []
    for r in doc.get("outliers", []):
        vid = r.get("videoId") or ""
        if not VIDEO_ID.match(vid):
            continue
        score = r.get("outlierScore")
        out.append(VideoInfo(
            video_id=vid, title=r.get("title") or "", channel_id=doc.get("channelId") or info.get("channelId"),
            channel_title=info.get("title"),
            description=(f"NexLev outlier: {score} the channel's average views. " if score else "")
            + (r.get("description") or ""),
            duration_seconds=parse_clock(r.get("lengthText")), view_count=_int(r.get("viewCount")),
            published_at=_date(r.get("publishedAt")), thumbnail_url=_thumb(r.get("thumbnail")),
        ))
    return out


@dataclass
class NexLevAPI:
    api_key: str
    base_url: str = BASE_URL
    timeout: float = 60.0
    transport: httpx.BaseTransport | None = field(default=None, repr=False)  # tests
    calls: int = 0

    def _get(self, path: str, params: dict[str, Any]) -> dict:
        with httpx.Client(base_url=self.base_url, timeout=self.timeout, transport=self.transport) as client:
            r = client.get(path, params={k: v for k, v in params.items() if v is not None},
                           headers={"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"})
        self.calls += 1
        if r.status_code == 401:
            raise NexLevError("NexLev refused the API key (401): check NEXLEV_API_KEY")
        if r.status_code == 403:
            raise NexLevError("NexLev denied access (403): the NexLev API needs NexLev Pro or the n8n Pro package "
                              "on the account that created the key")
        if r.status_code == 429:
            raise NexLevQuotaError("NexLev quota or rate limit reached (429)")
        if r.status_code >= 400:
            raise NexLevError(f"NexLev answered {r.status_code}: {r.text[:200]}")
        try:
            doc = r.json()
        except ValueError as exc:
            raise NexLevError("NexLev sent an unreadable answer") from exc
        return doc if isinstance(doc, dict) else {}

    def search(self, query: str, max_results: int, recent: bool) -> list[VideoInfo]:
        doc = self._get("/api/external/youtube/search", {
            "query": query, "type": "video",
            "sortBy": "views" if recent else "relevance",
            "uploadDate": "month" if recent else None,
        })
        return videos_from_search(doc)[:max_results]

    def channel_outliers(self, channel_id: str, max_results: int) -> list[VideoInfo]:
        doc = self._get("/api/external/channels/outliers",
                        {"id": channel_id, "maxVideos": 30, "minOutlierThreshold": 2.0})
        return videos_from_outliers(doc)[:max_results]
