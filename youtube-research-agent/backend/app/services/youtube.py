"""YouTube Data API v3 client (read-only, API-key authenticated).

Only public, read-only endpoints are used: search.list and videos.list.
Quota costs (per Google's documentation): search.list = 100 units,
videos.list = 1 unit per call.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

import httpx
import isodate

log = logging.getLogger(__name__)

API_BASE = "https://www.googleapis.com/youtube/v3"
SEARCH_COST = 100
VIDEOS_LIST_COST = 1

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_URL_PATTERNS = [
    re.compile(r"(?:v=|/videos/|embed/|youtu\.be/|/shorts/|/live/|/v/)([A-Za-z0-9_-]{11})"),
]


class YouTubeError(Exception):
    pass


class YouTubeQuotaExceeded(YouTubeError):
    pass


class YouTubeTransientError(YouTubeError):
    pass


def extract_video_id(url_or_id: str) -> str:
    candidate = url_or_id.strip()
    if _VIDEO_ID_RE.match(candidate):
        return candidate
    for pattern in _URL_PATTERNS:
        m = pattern.search(candidate)
        if m:
            return m.group(1)
    raise ValueError(f"Could not find a YouTube video id in {url_or_id!r}")


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


@dataclass
class VideoInfo:
    video_id: str
    title: str
    channel_id: str | None = None
    channel_title: str | None = None
    description: str = ""
    tags: list[str] = field(default_factory=list)
    published_at: datetime | None = None
    duration_seconds: int | None = None
    view_count: int | None = None
    like_count: int | None = None
    comment_count: int | None = None
    thumbnail_url: str | None = None
    live_broadcast: str | None = None
    language: str | None = None  # YouTube's audio language, or the title's

    @property
    def url(self) -> str:
        return watch_url(self.video_id)


class YouTubeClient(Protocol):
    def get_videos(self, video_ids: list[str]) -> list[VideoInfo]: ...

    def top_comments(self, video_id: str, max_results: int = 20) -> list[str]: ...

    def search(
        self, query: str, max_results: int, order: str = "relevance", published_after: datetime | None = None
    ) -> list[str]: ...

    # Quota units consumed since the client was created.
    units_used: int


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def parse_video_item(item: dict) -> VideoInfo:
    snippet = item.get("snippet", {})
    details = item.get("contentDetails", {})
    stats = item.get("statistics", {})
    duration = None
    if details.get("duration"):
        try:
            duration = int(isodate.parse_duration(details["duration"]).total_seconds())
        except (isodate.ISO8601Error, ValueError):
            duration = None
    thumbs = snippet.get("thumbnails", {})
    thumb = (thumbs.get("high") or thumbs.get("medium") or thumbs.get("default") or {}).get("url")
    return VideoInfo(
        video_id=item["id"],
        title=snippet.get("title", ""),
        channel_id=snippet.get("channelId"),
        channel_title=snippet.get("channelTitle"),
        description=snippet.get("description", ""),
        tags=snippet.get("tags", []) or [],
        published_at=_parse_dt(snippet.get("publishedAt")),
        duration_seconds=duration,
        view_count=_int(stats.get("viewCount")),
        like_count=_int(stats.get("likeCount")),  # may be hidden by the uploader
        comment_count=_int(stats.get("commentCount")),  # absent when comments are disabled
        thumbnail_url=thumb,
        language=snippet.get("defaultAudioLanguage") or snippet.get("defaultLanguage"),
        live_broadcast=snippet.get("liveBroadcastContent"),
    )


class YouTubeDataAPI:
    def __init__(
        self,
        api_key: str,
        region_code: str | None = None,
        relevance_language: str | None = None,
        http: httpx.Client | None = None,
        max_attempts: int = 3,
    ) -> None:
        self._key = api_key
        self._region = region_code
        self._lang = relevance_language
        self._http = http or httpx.Client(timeout=20.0)
        self._attempts = max_attempts
        self.units_used = 0

    def _get(self, path: str, params: dict, cost: int) -> dict:
        if not self._key:
            raise YouTubeError("YOUTUBE_API_KEY is not configured")
        params = {k: v for k, v in params.items() if v is not None}
        # Header rather than ?key=: keeps the key out of URLs, proxies and logs.
        headers = {"X-Goog-Api-Key": self._key}
        delay = 2.0
        for attempt in range(1, self._attempts + 1):
            try:
                resp = self._http.get(f"{API_BASE}/{path}", params=params, headers=headers)
            except httpx.TransportError as exc:
                if attempt == self._attempts:
                    raise YouTubeTransientError(f"Network error calling YouTube: {exc}") from exc
                time.sleep(delay)
                delay *= 2
                continue
            self.units_used += cost
            if resp.status_code == 200:
                return resp.json()
            reason = ""
            try:
                errors = resp.json().get("error", {}).get("errors", [])
                reason = errors[0].get("reason", "") if errors else ""
            except ValueError:
                pass
            if resp.status_code == 403 and reason in ("quotaExceeded", "dailyLimitExceeded"):
                raise YouTubeQuotaExceeded("YouTube Data API daily quota exhausted")
            if resp.status_code in (429, 500, 502, 503, 504) or reason in ("rateLimitExceeded", "userRateLimitExceeded"):
                if attempt == self._attempts:
                    raise YouTubeTransientError(f"YouTube API {resp.status_code} {reason}")
                time.sleep(delay)
                delay *= 2
                continue
            raise YouTubeError(f"YouTube API {resp.status_code} {reason}: {resp.text[:300]}")
        raise YouTubeTransientError("unreachable")

    def top_comments(self, video_id: str, max_results: int = 20) -> list[str]:
        """Most relevant existing top-level comments (commentThreads.list, 1 unit),
        so drafts add something new instead of repeating them."""
        try:
            data = self._get(
                "commentThreads",
                {"part": "snippet", "videoId": video_id, "order": "relevance",
                 "maxResults": max(1, min(max_results, 100)), "textFormat": "plainText"},
                1,
            )
        except (YouTubeQuotaExceeded, YouTubeTransientError):
            raise
        except YouTubeError as exc:
            if "commentsDisabled" in str(exc) or "videoNotFound" in str(exc):
                return []
            raise
        out = []
        for item in data.get("items", []):
            snip = item.get("snippet", {}).get("topLevelComment", {}).get("snippet", {})
            text = (snip.get("textOriginal") or snip.get("textDisplay") or "").strip()
            if text:
                out.append(text[:500])
        return out

    def get_videos(self, video_ids: list[str]) -> list[VideoInfo]:
        out: list[VideoInfo] = []
        for i in range(0, len(video_ids), 50):
            chunk = video_ids[i : i + 50]
            data = self._get(
                "videos",
                {"part": "snippet,contentDetails,statistics", "id": ",".join(chunk), "maxResults": 50},
                VIDEOS_LIST_COST,
            )
            out.extend(parse_video_item(item) for item in data.get("items", []))
        return out

    def search(
        self, query: str, max_results: int, order: str = "relevance", published_after: datetime | None = None
    ) -> list[str]:
        data = self._get(
            "search",
            {
                "part": "snippet",
                "type": "video",
                "q": query,
                "maxResults": max(1, min(max_results, 50)),
                "order": order,
                "safeSearch": "moderate",
                "regionCode": self._region,
                "relevanceLanguage": self._lang,
                "publishedAfter": published_after.strftime("%Y-%m-%dT%H:%M:%SZ") if published_after else None,
            },
            SEARCH_COST,
        )
        return [item["id"]["videoId"] for item in data.get("items", []) if item.get("id", {}).get("videoId")]


def fetch_transcript(video_id: str, provider: str) -> str | None:
    """Optional transcript retrieval.

    The YouTube Data API only lets a video's owner download caption tracks, so
    there is no official way to read another channel's transcript. The
    `youtube_transcript_api` provider is an unofficial third-party library;
    it is off by default and must be enabled explicitly (TRANSCRIPT_PROVIDER).
    """
    if provider != "youtube_transcript_api":
        return None
    try:
        from youtube_transcript_api import YouTubeTranscriptApi  # type: ignore[import-not-found]
    except ImportError:
        log.warning("TRANSCRIPT_PROVIDER=youtube_transcript_api but the package is not installed")
        return None
    try:
        fetched = YouTubeTranscriptApi().fetch(video_id)
        text = " ".join(snippet.text for snippet in fetched)
        return text[:60_000] or None
    except Exception as exc:  # library raises many specific types
        log.info("No transcript for %s: %s", video_id, exc)
        return None
