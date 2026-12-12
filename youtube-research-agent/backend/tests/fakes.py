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
        exact = [v.video_id for v in self.videos.values() if v.title == query]
        if exact:  # searching an exact title finds that video
            return exact[:max_results]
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
        self.transcripts: dict[str, str | None] = {}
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

    def read_suggestion_cards(self, screenshot_jpeg: bytes) -> list:
        """Cards 'seen' on the screenshot: set `screen_cards` (a list, or a
        callable returning one) in a test."""
        self._tick()
        self.screens_read = getattr(self, "screens_read", 0) + 1
        cards = getattr(self, "screen_cards", [])
        return list(cards() if callable(cards) else cards)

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
        self.transcripts[video.video_id] = video.transcript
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


def node(text="", desc="", rid="", clickable=False, bounds=(0, 0, 1080, 2400), children=(),
         cls="android.view.View", focused=False):
    b = f"[{bounds[0]},{bounds[1]}][{bounds[2]},{bounds[3]}]"
    inner = "".join(children)
    return (f'<node text="{text}" content-desc="{desc}" resource-id="{rid}" class="{cls}" '
            f'package="com.google.android.youtube" clickable="{str(clickable).lower()}" '
            f'focused="{str(focused).lower()}" bounds="{b}">{inner}</node>')


def screen(*children) -> str:
    return "<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation=\"0\">" + node(
        children=children) + "</hierarchy>"


PLAYER = screen(
    node(desc="Video player", clickable=True, bounds=(0, 0, 1080, 600)),
    node(text="...more", clickable=True, bounds=(800, 650, 1000, 700)),
    node(desc="like this video along with 1.2K other people", rid="com.google.android.youtube:id/like_button",
         clickable=True, bounds=(0, 800, 200, 900)),
    node(text="Subscribe", clickable=True, bounds=(800, 720, 1060, 790)),
)

HOME = screen(
    node(desc="Search", clickable=True, rid="com.google.android.youtube:id/menu_item_1", bounds=(900, 60, 1000, 160)),
    node(desc="Notifications", clickable=True, bounds=(780, 60, 880, 160)),
)
SEARCH_BOX = screen(
    node(text="Search YouTube", rid="com.google.android.youtube:id/search_edit_text", cls="android.widget.EditText",
         clickable=True, focused=True, bounds=(120, 60, 900, 160)),
)
COMMENT_BOX = screen(
    node(text="Add a comment...", cls="android.widget.EditText", clickable=True, focused=True, bounds=(0, 1800, 1080, 1900)),
)


def results_screen(*titles: str, channel: str = "Baker") -> str:
    return screen(*[
        node(desc=f"{t} - 10 minutes, 2 seconds - Go to channel - {channel} - 12K views - 2 weeks ago - play video",
             clickable=True, bounds=(0, 200 + i * 400, 1080, 580 + i * 400))
        for i, t in enumerate(titles)
    ])


class FakeDevice:
    """Scripted device. `screens` is consumed one per ui_elements() call; when
    empty, PLAYER is returned. Taps go through the real EngagementGuard."""

    youtube_package = "com.google.android.youtube"

    def __init__(self, connected: bool = True) -> None:
        from app.services.ui import EngagementGuard

        self.connected = connected
        self.fail_open = False
        self.log: list[str] = []
        self.screens: list[str] = []
        self.guard = EngagementGuard()
        self._current = PLAYER
        # Optional: query -> result titles. When set, the fake behaves like the
        # app for search (home -> search box -> results).
        self.app_results = None

    def status(self) -> DeviceInfo:
        return DeviceInfo(connected=self.connected, serial="host:5555", model="Pixel", android_version="14",
                          detail=None if self.connected else "offline")

    def connect(self) -> DeviceInfo:
        self.log.append("connect")
        return self.status()

    def open_app(self, package: str) -> None:
        self.log.append(f"open_app {package}")
        if self.app_results is not None:
            self._current = HOME

    def open_video(self, url: str) -> None:
        if self.fail_open:
            raise DeviceError("simulated playback failure")
        self.log.append(f"open {url}")
        self._current = PLAYER

    def screenshot(self) -> bytes:
        self.log.append("screenshot")
        return PNG

    def ui_elements(self):
        from app.services.ui import parse_ui_dump

        if self.screens:
            self._current = self.screens.pop(0)
        return parse_ui_dump(self._current)

    def tap(self, x: int, y: int):
        from app.services.ui import parse_ui_dump

        target = self.guard.check_tap(parse_ui_dump(self._current), x, y)
        self.log.append(f"tap {target.label}")
        if self.app_results is not None and "menu_item_1" in target.label:
            self._current = SEARCH_BOX
        return target

    def tap_seen(self, x: int, y: int):
        from app.services.ui import parse_ui_dump

        target = self.guard.check_screenshot_tap(parse_ui_dump(self._current), x, y)
        self.log.append(f"tap_seen {target.label}")
        return target

    def swipe(self, x1, y1, x2, y2, duration_ms=400) -> None:
        self.log.append("swipe")

    def press_back(self) -> None:
        self.log.append("back")

    def type_search(self, query: str) -> str:
        from app.services.ui import parse_ui_dump, sanitize_search_query

        text = sanitize_search_query(query)
        self.guard.check_text_input(parse_ui_dump(self._current))
        self.log.append(f"type {text}")
        if self.app_results is not None:
            self._current = results_screen(*self.app_results(text))
        return text

    def stop_playback(self) -> None:
        self.log.append("stop")
        self._current = PLAYER

    def pause_playback(self) -> None:
        self.log.append("pause")


class Clock:
    def __init__(self, start: datetime) -> None:
        self.t = start

    def __call__(self) -> datetime:
        return self.t

    def advance(self, **kw) -> None:
        self.t += timedelta(**kw)


def _top_comments(self, video_id: str, max_results: int = 20) -> list[str]:
    self.units_used += 1
    self.comment_reads = getattr(self, "comment_reads", []) + [video_id]
    return ["Great video!", "What flour do you use?"]


FakeYouTube.top_comments = _top_comments
