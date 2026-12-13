"""NexLev as a video source, through the NexLev REST API
(https://docs.nexlev.io/docs/api/quickstart). Finding videos this way spends
NexLev quota (1 per request) and no YouTube Data API quota.

    NEXLEV_API_KEY   from the NexLev dashboard: Nexlev API -> Create API Key
                     (the API needs NexLev Pro or the n8n Pro package)

Read-only operations used:
- GET /api/external/youtube/search      live YouTube search (20 requests a minute)
- GET /api/external/channels/outliers   a channel's videos that beat its average
- GET /api/external/videos/details      a video's title, length, tags, counts
- GET /api/external/videos/comments     a video's top comments
- GET /api/external/videos/transcript   a video's transcript
- POST /api/external/similar-videos/videos  videos like a given one (10 quota)
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

import httpx

from app.services.youtube import VideoInfo, YouTubeQuotaExceeded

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

    def similar_videos(self, video_id: str, max_results: int) -> list[VideoInfo]: ...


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


def videos_from_similar(doc: Any) -> list[VideoInfo]:
    """POST /api/external/similar-videos/videos: a list ranked by similarity."""
    if isinstance(doc, dict):
        items = doc.get("results") or doc.get("videos") or []  # REST: list or results; MCP: videos
    else:
        items = doc if isinstance(doc, list) else []
    out = []
    for r in items:
        vid = (r or {}).get("videoId") or ""
        if r.get("type", "video") != "video" or not VIDEO_ID.match(vid):
            continue
        score = r.get("similarity_score")
        out.append(VideoInfo(
            video_id=vid, title=r.get("title") or "", channel_id=r.get("channelId"),
            channel_title=r.get("channelTitle"),
            description=(f"NexLev similarity {score}/100. " if score is not None else "") + (r.get("description") or ""),
            duration_seconds=parse_clock(r.get("lengthText")), view_count=_int(r.get("viewCount")),
            thumbnail_url=_thumb(r.get("thumbnail")),
        ))
    return out


@dataclass
class NexLevAPI:
    api_key: str
    base_url: str = BASE_URL
    timeout: float = 60.0
    transport: httpx.BaseTransport | None = field(default=None, repr=False)  # tests
    calls: int = 0
    via = "api"

    def _get_any(self, path: str, params: dict[str, Any], *, body: dict | None = None) -> Any:
        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        with httpx.Client(base_url=self.base_url, timeout=self.timeout, transport=self.transport) as client:
            if body is not None:
                r = client.post(path, json=body, headers=headers)
            else:
                r = client.get(path, params={k: v for k, v in params.items() if v is not None}, headers=headers)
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
            return r.json()
        except ValueError as exc:
            raise NexLevError("NexLev sent an unreadable answer") from exc

    def _get(self, path: str, params: dict[str, Any]) -> dict:
        doc = self._get_any(path, params)
        return doc if isinstance(doc, dict) else {}

    def search_videos(self, query: str, sort: str = "relevance", upload_date: str | None = None) -> list[VideoInfo]:
        doc = self._get("/api/external/youtube/search", {
            "query": query, "type": "video", "sortBy": sort, "uploadDate": upload_date})
        return videos_from_search(doc)

    def search(self, query: str, max_results: int, recent: bool) -> list[VideoInfo]:
        return self.search_videos(query, "views" if recent else "relevance", "month" if recent else None)[:max_results]

    def channel_outliers(self, channel_id: str, max_results: int) -> list[VideoInfo]:
        doc = self._get("/api/external/channels/outliers",
                        {"id": channel_id, "maxVideos": 30, "minOutlierThreshold": 2.0})
        return videos_from_outliers(doc)[:max_results]

    def similar_videos(self, video_id: str, max_results: int) -> list[VideoInfo]:
        """Videos like this one by topic and audience (10 NexLev quota a call)."""
        doc = self._get_any("/api/external/similar-videos/videos", {}, body={"videoId": video_id})
        return [v for v in videos_from_similar(doc) if v.video_id != video_id][:max_results]

    def details(self, video_id: str) -> VideoInfo | None:
        return video_from_details(_first(self._get_any("/api/external/videos/details", {"videoId": video_id})))

    def comments(self, video_id: str) -> list[str]:
        doc = _first(self._get_any("/api/external/videos/comments", {"videoId": video_id}))
        return [str(c.get("textDisplay") or "").strip()[:500] for c in doc.get("data", []) if c.get("textDisplay")]

    def transcript(self, video_id: str) -> str | None:
        doc = _first(self._get_any("/api/external/videos/transcript", {"videoId": video_id}))
        text = " ".join(str(s.get("text") or "").replace("\n", " ").strip() for s in doc.get("transcript") or [])
        return text[:60_000] or None


def video_from_details(item: dict) -> VideoInfo | None:
    vid = item.get("id") or item.get("videoId") or ""
    if not VIDEO_ID.match(vid):
        return None
    return VideoInfo(
        video_id=vid, title=item.get("title") or "", channel_id=item.get("channelId"),
        channel_title=item.get("channelTitle"), description=item.get("description") or "",
        tags=[t for t in item.get("keywords") or [] if isinstance(t, str)],
        published_at=_date(item.get("publishedAt") or item.get("publishDate")),
        duration_seconds=_int(item.get("lengthSeconds")), view_count=_int(item.get("viewCount")),
        like_count=_int(item.get("likeCount")), thumbnail_url=_thumb(item.get("thumbnail")),
        live_broadcast="live" if item.get("isLiveContent") and not _int(item.get("lengthSeconds")) else "none",
    )


def _first(doc: Any) -> dict:
    if isinstance(doc, list):
        return doc[0] if doc and isinstance(doc[0], dict) else {}
    return doc if isinstance(doc, dict) else {}


NexLevAPIRaw = NexLevAPI  # older name


class NexLevYouTube:
    """The agent's YouTube client, with NexLev doing what it can: search, video
    details, comments and transcripts. Each call falls back to the YouTube
    Data API if NexLev fails, so `units_used` counts only YouTube units."""

    via_nexlev = True

    def __init__(self, nexlev, fallback) -> None:  # nexlev: NexLevAPI or NexLevMCP
        self.nexlev = nexlev
        self.fallback = fallback
        self._seen: dict[str, VideoInfo] = {}  # from search results: no extra NexLev call for details
        self.errors: list[str] = []
        self.allow_fallback = lambda: True  # the agent narrows this to the quota budget

    @property
    def units_used(self) -> int:
        return self.fallback.units_used

    @property
    def nexlev_calls(self) -> int:
        return self.nexlev.calls

    def _fail(self, what: str, exc: Exception) -> None:
        log.warning("NexLev %s failed, using the YouTube API: %s", what, exc)
        self.errors.append(f"{what}: {exc}")

    def search(self, query: str, max_results: int, order: str = "relevance", published_after: datetime | None = None):
        try:
            videos = self.nexlev.search_videos(query, "date" if order == "date" else "relevance",
                                               "year" if published_after else None)[:max_results]
        except (NexLevError, httpx.HTTPError) as exc:
            self._fail("search", exc)
            if not self.allow_fallback():
                raise YouTubeQuotaExceeded(f"NexLev search failed ({exc}) and the YouTube quota budget is used up")
            return self.fallback.search(query, max_results, order=order, published_after=published_after)
        for v in videos:
            self._seen[v.video_id] = v
        return [v.video_id for v in videos]

    def get_videos(self, video_ids: list[str]) -> list[VideoInfo]:
        out, missing = [], []
        for vid in video_ids:
            if vid in self._seen:
                out.append(self._seen[vid])
                continue
            try:
                info = self.nexlev.details(vid)
            except (NexLevError, httpx.HTTPError) as exc:
                self._fail("video details", exc)
                missing.append(vid)
                continue
            if info is not None:
                out.append(info)
        if missing:
            out.extend(self.fallback.get_videos(missing))
        return out

    def top_comments(self, video_id: str, max_results: int = 20) -> list[str]:
        try:
            return self.nexlev.comments(video_id)[:max_results]
        except (NexLevError, httpx.HTTPError) as exc:
            self._fail("comments", exc)
            return self.fallback.top_comments(video_id, max_results)

    def transcript(self, video_id: str) -> str | None:
        try:
            return self.nexlev.transcript(video_id)
        except (NexLevError, httpx.HTTPError) as exc:
            self._fail("transcript", exc)
            return None
