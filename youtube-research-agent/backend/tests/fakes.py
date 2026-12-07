"""Deterministic stand-ins for YouTube, Claude and the device, used by tests only."""

from __future__ import annotations

import hashlib
import io
from datetime import datetime, timedelta, timezone

from PIL import Image

from app.services.claude import (
    ClaudeUnavailable,
    NicheContext,
    SampleAnalysis,
    TriageItem,
    TriageResult,
    Usage,
    VideoDecision,
    VideoForReview,
)
from app.services.device import DeviceError, DeviceInfo
from app.services.youtube import SEARCH_COST, VIDEOS_LIST_COST, VideoInfo, YouTubeQuotaExceeded


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (1080, 2400), (30, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


PNG = _png()


class FakeYouTube:
    """Each query returns `per_query` ids; ids are deterministic per query so a
    repeated query returns the same videos (to exercise de-duplication)."""

    def __init__(self, per_query: int = 5) -> None:
        self.units_used = 0
        self.per_query = per_query
        self.searches: list[tuple[str, str]] = []
        self.quota_exceeded = False
        self.videos: dict[str, VideoInfo] = {}
        self.add("SAMPLE00001", "How to start sourdough baking at home", 900)

    def add(self, vid: str, title: str, duration: int = 600, live: str = "none") -> None:
        self.videos[vid] = VideoInfo(
            video_id=vid,
            title=title,
            channel_id="UC" + vid,
            channel_title="Channel " + vid[:4],
            description=f"Description of {title}",
            tags=["baking"],
            published_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
            duration_seconds=duration,
            view_count=1000,
            like_count=50,
            comment_count=5,
            live_broadcast=live,
        )

    def get_videos(self, ids: list[str]) -> list[VideoInfo]:
        self.units_used += VIDEOS_LIST_COST
        return [self.videos[i] for i in ids if i in self.videos]

    def search(self, query, max_results, order="relevance", published_after=None):
        if self.quota_exceeded:
            raise YouTubeQuotaExceeded("quota")
        self.units_used += SEARCH_COST
        self.searches.append((query, order))
        ids = []
        for n in range(min(self.per_query, max_results)):
            slug = hashlib.md5(query.encode()).hexdigest()[:6]
            vid = f"{slug}{n:05d}"
            if vid not in self.videos:
                # Every third result is off-topic so triage has something to skip.
                title = f"{query} part {n}" if n % 3 else f"Unrelated celebrity gossip {n}"
                self.add(vid, title)
            ids.append(vid)
        return ids


class FakeBrain:
    model = "fake-claude"

    def __init__(self) -> None:
        self.usage = Usage()
        self.unavailable = False
        self.evaluated: list[tuple[str, int]] = []  # (video_id, frames)
        self.triaged: list[str] = []

    def _tick(self) -> None:
        if self.unavailable:
            raise ClaudeUnavailable("simulated outage")
        self.usage.input_tokens += 100
        self.usage.output_tokens += 20

    def analyse_sample(self, video: VideoForReview, niche, keywords) -> SampleAnalysis:
        self._tick()
        return SampleAnalysis(
            niche="Home sourdough baking",
            summary=f"Sample: {video.title}",
            subtopics=["starter", "shaping"],
            keywords=["sourdough", "levain"],
            target_audience="home bakers",
            content_format="tutorial",
            what_makes_it_valuable="clear steps",
            search_queries=["sourdough starter tips", "sourdough shaping", "levain schedule"],
        )

    def triage(self, ctx: NicheContext, videos: list[VideoForReview]) -> TriageResult:
        self._tick()
        items = []
        for v in videos:
            self.triaged.append(v.video_id)
            relevant = "gossip" not in v.title.lower()
            items.append(
                TriageItem(video_id=v.video_id, relevance_score=85 if relevant else 10,
                           worth_deeper_look=relevant, reason="on topic" if relevant else "off topic")
            )
        return TriageResult(items=items)

    def evaluate(self, ctx, video, frames, recent, allow_comment_draft) -> VideoDecision:
        self._tick()
        self.evaluated.append((video.video_id, len(frames)))
        n = len(self.evaluated)
        decision = ["SAVE", "ANALYSE", "COMMENT_DRAFT", "SKIP"][n % 4]
        if decision == "COMMENT_DRAFT" and not allow_comment_draft:
            decision = "ANALYSE"
        return VideoDecision(
            decision=decision,
            relevance_score=12,  # deliberately out of range: agent must clamp to 10
            quality_score=7,
            similarity_score=6,
            audience_interest_score=7,
            novelty_score=5,
            offers_something_new=True,
            deserves_further_analysis=decision != "SKIP",
            explanation=f"Decision {decision} based on title and frames ({len(frames)})",
            summary=f"Summary of {video.title}",
            key_topics=["starter"],
            discussion_points=["hydration"],
            insights=["use a warm spot"],
            watch_notes=f"{len(frames)} frames",
            comment_draft="Your point about hydration at 4:10 was useful — does it change for whole wheat?"
            if decision == "COMMENT_DRAFT" else None,
            comment_rationale="Specific question" if decision == "COMMENT_DRAFT" else None,
        )


class FakeDevice:
    def __init__(self, connected: bool = True) -> None:
        self.connected = connected
        self.fail_open = False
        self.log: list[str] = []

    def status(self) -> DeviceInfo:
        return DeviceInfo(connected=self.connected, serial="host:5555", model="Pixel", android_version="14",
                          detail=None if self.connected else "offline")

    def connect(self) -> DeviceInfo:
        self.log.append("connect")
        return self.status()

    def open_video(self, url: str) -> None:
        if self.fail_open:
            raise DeviceError("simulated playback failure")
        self.log.append(f"open {url}")

    def screenshot(self) -> bytes:
        self.log.append("screenshot")
        return PNG

    def stop_playback(self) -> None:
        self.log.append("stop")


class Clock:
    def __init__(self, start: datetime) -> None:
        self.t = start

    def __call__(self) -> datetime:
        return self.t

    def advance(self, **kw) -> None:
        self.t += timedelta(**kw)
