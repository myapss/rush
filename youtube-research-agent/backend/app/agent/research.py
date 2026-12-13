"""The research agent: sample understanding, discovery, triage, watching, decisions."""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import quote_plus

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.agent import activity
from app.agent.filters import skip_reason
from app.services.nexlev import NexLevError, NexLevSource
from app.agent.schedule import can_discover, daily_usage, local_day_bounds
from app.models import (
    ActivityLog,
    AgentState,
    Campaign,
    CampaignStatus,
    CommentDraft,
    Decision,
    DeviceConnection,
    DeviceStatus,
    DiscoveredVideo,
    ResearchSession,
    SampleVideo,
    SessionStatus,
    VideoAnalysis,
    VideoStatus,
    utcnow,
)
from app.services.claude import (
    ClaudeRefusal,
    ClaudeUnavailable,
    NicheContext,
    ResearchBrain,
    VideoForReview,
)
from app.services.device import DeviceController, DeviceError, Frame
from app.config import get_settings
from app.services.navigator import (
    AdPolicy,
    SuggestionCard,
    WatchResult,
    normalize_title,
    on_watch_page,
    read_suggestions,
    search_in_app,
    tap_suggestion,
    wait_out_ads,
    watch_and_capture,
)
from app.services.youtube import (
    VideoInfo,
    YouTubeClient,
    YouTubeError,
    YouTubeQuotaExceeded,
    fetch_transcript,
    watch_url,
)

log = logging.getLogger(__name__)

TRIAGE_BATCH = 30
# Videos found through suggestions on the phone have no YouTube id until
# the API identifies them; until then they carry this prefix.
SUGGESTION_END_MARGIN_S = 20
SUGGESTION_PAGES = 4  # scrolls of the list read under a video
SUGGESTED_PREFIX = "app-"
SUGGESTION_LOOKUPS_PER_PICK = 3  # NexLev checks before giving up on a page's candidates


def suggested_id(title: str, channel: str | None) -> str:
    key = f"{normalize_title(title)}|{normalize_title(channel or '')}"
    return SUGGESTED_PREFIX + hashlib.sha1(key.encode()).hexdigest()[:20]


def is_suggested_id(video_id: str) -> bool:
    return video_id.startswith(SUGGESTED_PREFIX)


def _card_note(card: SuggestionCard) -> str:
    bits = ["Seen as a YouTube suggestion on the research phone (no API data yet)."]
    if card.views is not None:
        bits.append(f"About {card.views:,} views.")
    if card.age:
        bits.append(f"Uploaded {card.age}.")
    return " ".join(bits)
RETRY_AFTER_FAILURE = timedelta(minutes=5)


def _clamp(value: int | None, lo: int, hi: int) -> int | None:
    if value is None:
        return None
    return max(lo, min(hi, int(value)))


def _transcript_reason(watch) -> str:
    if watch.transcript:
        return ""
    why = [n for n in watch.notes if n.startswith("transcript")]
    return f" ({why[0][:160]})" if why else ""


def _review_from_info(info: VideoInfo, transcript: str | None = None) -> VideoForReview:
    return VideoForReview(
        video_id=info.video_id,
        title=info.title,
        channel_title=info.channel_title,
        description=info.description,
        tags=info.tags,
        published_at=info.published_at.isoformat() if info.published_at else None,
        duration_seconds=info.duration_seconds,
        view_count=info.view_count,
        like_count=info.like_count,
        comment_count=info.comment_count,
        transcript=transcript,
    )


def _review_from_row(v: DiscoveredVideo, transcript: str | None = None) -> VideoForReview:
    return VideoForReview(
        video_id=v.youtube_video_id,
        title=v.title,
        channel_title=v.channel_title,
        description=v.description or "",
        tags=v.tags or [],
        published_at=v.published_at.isoformat() if v.published_at else None,
        duration_seconds=v.duration_seconds,
        view_count=v.view_count,
        like_count=v.like_count,
        comment_count=v.comment_count,
        transcript=transcript,
        app_search_rank=v.app_search_rank,
    )


@dataclass
class SessionStats:
    discovered: int = 0
    analysed: int = 0
    watched: int = 0
    saved: int = 0
    skipped: int = 0
    drafts: int = 0


class SessionAborted(Exception):
    pass


class ResearchAgent:
    def __init__(
        self,
        session_maker: sessionmaker[Session],
        youtube: YouTubeClient,
        brain: ResearchBrain,
        device: DeviceController | None,
        transcript_provider: str = "none",
        nexlev: NexLevSource | None = None,
        now: Callable[[], datetime] = utcnow,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.sm = session_maker
        self.youtube = youtube
        self.brain = brain
        self.device = device
        self.transcript_provider = transcript_provider
        self.nexlev = nexlev
        self.now = now
        self.sleep = sleep
        # Per session: whether the YouTube quota budget ran out (suggestions
        # mode then takes over) and how much watching time is left.
        self._quota_out = False
        self._watch_time_left = self._session_watch_time()
        self._deadline: datetime | None = None

    def _time_left(self) -> float:
        """Watching time this session may still start: the watching budget, and
        never past the wall-clock deadline. Ads, navigation and analysis take
        time too, so the budget alone let a run outlast the stale timeout (its
        phone lock then expired and the next run took the same phone)."""
        left = float(self._watch_time_left)
        if self._deadline is not None:
            left = min(left, (self._deadline - self.now()).total_seconds())
        return left

    @staticmethod
    def _session_watch_time() -> int:
        # Keep a session's total watching inside the stale-session timeout.
        return max(600, (get_settings().session_stale_after_minutes - 20) * 60)

    # ------------------------------------------------------------------
    # Step A: understand the sample
    # ------------------------------------------------------------------
    def analyse_sample(self, sample_id: int) -> bool:
        with self.sm() as db:
            sample = db.get(SampleVideo, sample_id)
            if sample is None:
                return False
            campaign = db.get(Campaign, sample.campaign_id)
            assert campaign is not None
            try:
                infos = self.youtube.get_videos([sample.youtube_video_id])
                if not infos:
                    raise YouTubeError("Video not found or not public")
                info = infos[0]
                transcript = self._transcript(info.video_id)
                sample.title = info.title
                sample.channel_title = info.channel_title
                sample.description = info.description
                sample.tags = info.tags
                sample.duration_seconds = info.duration_seconds
                sample.transcript_available = transcript is not None
                result = self.brain.analyse_sample(_review_from_info(info, transcript), campaign.niche, campaign.keywords)
            except (YouTubeError, ClaudeUnavailable, ClaudeRefusal) as exc:
                sample.status = "failed"
                sample.error = str(exc)
                activity.record(
                    db, "sample_failed", f"Could not analyse sample: {exc}", campaign_id=campaign.id, level="error"
                )
                db.commit()
                return False

            sample.status = "analysed"
            sample.error = None
            sample.analysis = result.model_dump()
            sample.analysed_at = self.now()
            campaign.active_sample_id = sample.id
            campaign.niche_profile = {
                "detected_niche": result.niche,
                "summary": result.summary,
                "subtopics": result.subtopics,
                "keywords": result.keywords,
                "target_audience": result.target_audience,
                "content_format": result.content_format,
                "what_makes_it_valuable": result.what_makes_it_valuable,
            }
            # New queries go first; keep earlier ones (deduplicated) so research continues to cover them.
            merged: list[str] = []
            for q in [*result.search_queries, *campaign.keywords, *campaign.search_queries]:
                q = q.strip()
                if q and q.lower() not in {m.lower() for m in merged}:
                    merged.append(q)
            campaign.search_queries = merged[:30]
            campaign.next_query_index = 0
            if campaign.agent_state == AgentState.NEEDS_SAMPLE:
                campaign.agent_state = AgentState.WAITING
            activity.record(
                db,
                "sample_analysed",
                f"Sample analysed: niche '{result.niche}', {len(result.search_queries)} search queries generated",
                campaign_id=campaign.id,
                data={"sample_id": sample.id, "queries": result.search_queries},
            )
            db.commit()
            return True

    # ------------------------------------------------------------------
    # Full research session (Steps B, C, D)
    # ------------------------------------------------------------------
    def run_session(self, campaign_id: int, trigger: str = "schedule") -> int | None:
        with self.sm() as db:
            campaign = db.get(Campaign, campaign_id)
            if campaign is None or campaign.status != CampaignStatus.RUNNING:
                return None
            session = ResearchSession(campaign_id=campaign_id, trigger=trigger, started_at=self.now())
            db.add(session)
            campaign.agent_state = AgentState.RESEARCHING
            campaign.agent_state_detail = "Research session in progress"
            db.flush()
            activity.record(db, "session_started", f"Research session #{session.id} started ({trigger})",
                            campaign_id=campaign_id, session_id=session.id)
            db.commit()
            session_id = session.id

        stats = SessionStats()
        brain_in, brain_out = self.brain.usage.input_tokens, self.brain.usage.output_tokens
        yt_units_start = self.youtube.units_used
        nexlev_start = getattr(self.youtube, "nexlev_calls", 0)
        nexlev_errors_start = len(getattr(self.youtube, "errors", []))
        status, error = SessionStatus.COMPLETED, None
        self._quota_out = False
        self._watch_time_left = self._session_watch_time()
        self._deadline = self.now() + timedelta(seconds=self._session_watch_time())
        try:
            self._ensure_sample(campaign_id)
            self._discover(campaign_id, session_id, stats)
            self._discover_nexlev(campaign_id, session_id, stats)
            self._triage(campaign_id, session_id, stats)
            self._analyse(campaign_id, session_id, stats)
            self._follow_suggestions(campaign_id, session_id, stats)
        except SessionAborted as exc:
            status, error = SessionStatus.ABORTED, str(exc)
        except (ClaudeUnavailable, YouTubeError, DeviceError) as exc:
            status, error = SessionStatus.FAILED, str(exc)
        except Exception as exc:  # keep the scheduler alive; record unexpected failures
            log.exception("Unexpected error in research session %s", session_id)
            status, error = SessionStatus.FAILED, f"Unexpected error: {exc!r}"

        with self.sm() as db:
            session = db.get(ResearchSession, session_id)
            campaign = db.get(Campaign, campaign_id)
            assert session is not None and campaign is not None
            session.status = status
            session.error = error
            session.finished_at = self.now()
            session.videos_discovered = stats.discovered
            session.videos_analysed = stats.analysed
            session.videos_watched = stats.watched
            session.videos_saved = stats.saved
            session.videos_skipped = stats.skipped
            session.drafts_created = stats.drafts
            session.youtube_quota_units = self.youtube.units_used - yt_units_start
            session.claude_input_tokens = self.brain.usage.input_tokens - brain_in
            session.claude_output_tokens = self.brain.usage.output_tokens - brain_out
            if getattr(self.youtube, "via_nexlev", False):
                errors = self.youtube.errors[nexlev_errors_start:]
                activity.record(
                    db, "nexlev_usage",
                    f"NexLev {'MCP' if getattr(self.youtube.nexlev, 'via', '') == 'mcp' else 'API'}: "
                    f"{self.youtube.nexlev_calls - nexlev_start} requests for search, details, "
                    f"comments and transcripts"
                    + (f"; {len(errors)} fell back to the YouTube API (last: {errors[-1]})" if errors else ""),
                    campaign_id=campaign_id, session_id=session_id,
                    data={"requests": self.youtube.nexlev_calls - nexlev_start, "fallbacks": len(errors)},
                )
            session.summary = (
                f"Discovered {stats.discovered}, analysed {stats.analysed} (watched {stats.watched}), "
                f"saved {stats.saved}, skipped {stats.skipped}, {stats.drafts} comment drafts"
            )
            finished = self.now()
            if status == SessionStatus.FAILED:
                # Retry sooner than the normal interval after a transient failure.
                interval = timedelta(minutes=campaign.settings.session_interval_minutes)
                campaign.last_session_finished_at = finished - interval + RETRY_AFTER_FAILURE
                campaign.agent_state = AgentState.ERROR
                campaign.agent_state_detail = f"Last session failed, retrying in ~5 min: {error}"
            else:
                campaign.last_session_finished_at = finished
                if campaign.agent_state == AgentState.RESEARCHING:
                    campaign.agent_state = AgentState.WAITING
                    campaign.agent_state_detail = None
            activity.record(
                db,
                f"session_{status.value}",
                f"Session #{session_id} {status.value}: {session.summary}" + (f" — {error}" if error else ""),
                campaign_id=campaign_id,
                session_id=session_id,
                level="error" if status == SessionStatus.FAILED else "info",
            )
            db.commit()
        return session_id

    # ------------------------------------------------------------------
    def _check_running(self, db: Session, campaign: Campaign) -> None:
        db.refresh(campaign, attribute_names=["status"])
        if campaign.status != CampaignStatus.RUNNING:
            raise SessionAborted(f"campaign is {campaign.status.value}")

    def _ensure_sample(self, campaign_id: int) -> None:
        with self.sm() as db:
            campaign = db.get(Campaign, campaign_id)
            assert campaign is not None
            # Pending samples, plus failed ones while the campaign still has no queries
            # (e.g. the YouTube key was missing or the API was briefly unavailable).
            statuses = ["pending"] if campaign.search_queries else ["pending", "failed"]
            pending = db.scalars(
                select(SampleVideo.id).where(SampleVideo.campaign_id == campaign_id, SampleVideo.status.in_(statuses))
            ).all()
        for sample_id in pending:
            self.analyse_sample(sample_id)
        with self.sm() as db:
            campaign = db.get(Campaign, campaign_id)
            assert campaign is not None
            if not campaign.search_queries:
                campaign.agent_state = AgentState.NEEDS_SAMPLE
                db.commit()
                raise SessionAborted("no analysed sample video / search queries yet")

    def _context(self, db: Session, campaign: Campaign) -> NicheContext:
        sample = db.get(SampleVideo, campaign.active_sample_id) if campaign.active_sample_id else None
        return NicheContext(
            niche=campaign.niche,
            keywords=campaign.keywords or [],
            profile=campaign.niche_profile or {},
            sample_title=sample.title if sample else None,
            sample_summary=(sample.analysis or {}).get("summary") if sample else None,
        )

    # Step B --------------------------------------------------------------
    def _discover(self, campaign_id: int, session_id: int, stats: SessionStats) -> None:
        with self.sm() as db:
            campaign = db.get(Campaign, campaign_id)
            assert campaign is not None
            settings = campaign.settings
            usage = daily_usage(db, campaign_id, settings, self.now())
            # With NexLev doing the searches, the YouTube quota budget does not
            # limit discovery (YouTube is only the fallback).
            via_nexlev = getattr(self.youtube, "via_nexlev", False)
            if not (usage.discovered < settings.daily_discovery_limit if via_nexlev
                    else can_discover(usage, settings)):
                reasons = []
                if usage.discovered >= settings.daily_discovery_limit:
                    reasons.append(f"daily discovery limit reached ({usage.discovered}/{settings.daily_discovery_limit} "
                                   "videos today)")
                if not via_nexlev and usage.youtube_units + 100 > settings.daily_youtube_quota_units:
                    self._quota_out = True
                    reasons.append(f"YouTube quota budget reached ({usage.youtube_units}/"
                                   f"{settings.daily_youtube_quota_units} units today; a search needs 100)")
                activity.record(db, "discovery_skipped", "Discovery skipped: " + "; ".join(reasons),
                                campaign_id=campaign_id, session_id=session_id)
                db.commit()
                return
            queries = campaign.search_queries
            n = min(settings.queries_per_session, len(queries))
            start = campaign.next_query_index % len(queries)
            chosen = [(start + i) % len(queries) for i in range(n)]
            campaign.next_query_index = (start + n) % len(queries)
            session = db.get(ResearchSession, session_id)
            assert session is not None
            session.queries_used = [queries[i] for i in chosen]
            db.commit()

            sample_ids = set(db.scalars(select(SampleVideo.youtube_video_id).where(SampleVideo.campaign_id == campaign_id)))
            remaining = settings.daily_discovery_limit - usage.discovered
            units_left = settings.daily_youtube_quota_units - usage.youtube_units
            units_at_start = self.youtube.units_used
            app_search = (
                settings.device_search_enabled and self.device is not None and self._device_ready(db)
            )
            lookups_left = settings.daily_app_lookup_limit - self._app_lookups_today(db, campaign_id, settings)

            def can_spend(units: int) -> bool:
                return (self.youtube.units_used - units_at_start) + units <= units_left

            if via_nexlev:
                # NexLev searches are free of YouTube quota; the YouTube fallback is
                # only allowed while the budget still covers a search.
                self.youtube.allow_fallback = lambda: can_spend(101)

            for idx in chosen:
                self._check_running(db, campaign)
                if remaining <= 0:
                    break
                if not via_nexlev and (self.youtube.units_used - units_at_start) + 101 > units_left:
                    self._quota_out = True
                    break
                query = queries[idx]
                # Alternate ordering so the agent sees both established and fresh videos.
                order = "relevance" if idx % 2 == 0 else "date"
                published_after = self.now() - timedelta(days=90) if order == "date" else None
                try:
                    ids = self.youtube.search(query, settings.results_per_query, order=order, published_after=published_after)
                except YouTubeQuotaExceeded:
                    self._quota_out = True
                    campaign.agent_state_detail = "YouTube API quota exhausted; analysing already-discovered videos"
                    activity.record(db, "youtube_quota", "YouTube API quota exhausted", campaign_id=campaign_id,
                                    session_id=session_id, level="warning")
                    db.commit()
                    return
                known = set(
                    db.scalars(
                        select(DiscoveredVideo.youtube_video_id).where(
                            DiscoveredVideo.campaign_id == campaign_id, DiscoveredVideo.youtube_video_id.in_(ids)
                        )
                    )
                ) if ids else set()
                new_ids = [i for i in dict.fromkeys(ids) if i not in known and i not in sample_ids][:remaining]
                infos = self.youtube.get_videos(new_ids) if new_ids else []
                added = 0
                for info in infos:
                    if info.live_broadcast in ("live", "upcoming"):
                        continue
                    db.add(self._new_video(info, campaign_id, session_id, query))
                    added += 1
                remaining -= added
                stats.discovered += added
                activity.record(
                    db, "search", f"Searched '{query}' ({order}): {len(ids)} results, {added} new",
                    campaign_id=campaign_id, session_id=session_id,
                    data={"query": query, "order": order, "results": len(ids), "new": added},
                )
                db.commit()
                if app_search:
                    app_search, app_added, lookups_used = self._search_in_app(
                        db, campaign_id, session_id, query, ids, settings,
                        sample_ids=sample_ids, discover_left=remaining, lookups_left=lookups_left,
                        can_spend=can_spend,
                    )
                    remaining -= app_added
                    lookups_left -= lookups_used
                    stats.discovered += app_added
            # Quota left over: identify videos found earlier through suggestions.
            self._identify_suggested(db, campaign_id, session_id, lookups_left, can_spend)

    def _transcript(self, video_id: str) -> str | None:
        """NexLev's transcript when the YouTube client is NexLev-backed, else the
        optional TRANSCRIPT_PROVIDER."""
        reader = getattr(self.youtube, "transcript", None)
        if callable(reader):
            text = reader(video_id)
            if text:
                return text
        return fetch_transcript(video_id, self.transcript_provider)

    def _discover_nexlev(self, campaign_id: int, session_id: int, stats: SessionStats) -> None:
        """Find videos through NexLev: the breakout videos of a channel Claude has
        saved before, and a live YouTube search for the campaign's queries.
        No YouTube quota is used."""
        if self.nexlev is None:
            return
        with self.sm() as db:
            campaign = db.get(Campaign, campaign_id)
            assert campaign is not None
            settings = campaign.settings
            if not settings.nexlev_discovery:
                return
            usage = daily_usage(db, campaign_id, settings, self.now())
            remaining = settings.daily_discovery_limit - usage.discovered
            start, end = local_day_bounds(settings, self.now())
            used = db.scalar(select(func.count(ActivityLog.id)).join(
                ResearchSession, ResearchSession.id == ActivityLog.session_id).where(
                ActivityLog.campaign_id == campaign_id, ActivityLog.event.in_(("nexlev_search", "nexlev_error")),
                ResearchSession.started_at >= start, ResearchSession.started_at < end)) or 0
            searches_left = settings.daily_nexlev_searches - used
            if remaining <= 0:
                return
            queries = campaign.search_queries or []
            n = min(settings.queries_per_session, len(queries))
            first = (session_id * max(n, 1)) % len(queries) if queries else 0
            plan: list[tuple[str, str]] = []
            channel = self._outlier_channel(db, campaign_id)
            if channel:
                plan.append(("outliers", channel))
            if not getattr(self.youtube, "via_nexlev", False):
                # When NexLev already runs the main search, searching again here
                # would only spend NexLev quota twice on the same queries.
                plan += [("search", queries[(first + i) % len(queries)]) for i in range(n)]
            sample_ids = set(db.scalars(select(SampleVideo.youtube_video_id).where(SampleVideo.campaign_id == campaign_id)))
            for i, (kind, text) in enumerate(plan[:max(0, searches_left)]):
                self._check_running(db, campaign)
                if remaining <= 0:
                    break
                try:
                    infos = (self.nexlev.channel_outliers(text, settings.results_per_query) if kind == "outliers"
                             else self.nexlev.search(text, settings.results_per_query, recent=i % 2 == 0))
                except (NexLevError, httpx.HTTPError) as exc:
                    activity.record(db, "nexlev_error", f"NexLev unavailable, continuing without it: {exc}",
                                    campaign_id=campaign_id, session_id=session_id, level="warning")
                    db.commit()
                    return
                ids = [v.video_id for v in infos]
                known = set(db.scalars(select(DiscoveredVideo.youtube_video_id).where(
                    DiscoveredVideo.campaign_id == campaign_id, DiscoveredVideo.youtube_video_id.in_(ids)))) if ids else set()
                added = 0
                for info in infos:
                    if info.video_id in known or info.video_id in sample_ids or remaining <= 0:
                        continue
                    known.add(info.video_id)
                    db.add(self._new_video(info, campaign_id, session_id, text, via="nexlev"))
                    added += 1
                    remaining -= 1
                stats.discovered += added
                label = (f"breakout videos of {infos[0].channel_title or text}" if kind == "outliers" and infos
                         else f"breakout videos of channel {text}" if kind == "outliers"
                         else f"YouTube search '{text}'")
                activity.record(db, "nexlev_search", f"NexLev {label}: {len(infos)} results, {added} new",
                                campaign_id=campaign_id, session_id=session_id,
                                data={"kind": kind, "query": text[:200], "results": len(infos), "new": added})
                db.commit()
            self._discover_similar(db, campaign_id, session_id, settings, stats, remaining, sample_ids)

    def _discover_similar(self, db: Session, campaign_id: int, session_id: int, settings, stats: SessionStats,
                          remaining: int, sample_ids: set[str]) -> None:
        """Ask NexLev for videos like the latest video Claude saved that it has
        not been asked about before: once a session, within the daily cap
        (10 NexLev quota a lookup). They join the normal analyse/watch queue."""
        if remaining <= 0 or settings.daily_nexlev_similar <= 0 or not hasattr(self.nexlev, "similar_videos"):
            return
        start, end = local_day_bounds(settings, self.now())
        done = db.execute(select(ActivityLog.data, ResearchSession.started_at).join(
            ResearchSession, ResearchSession.id == ActivityLog.session_id).where(
            ActivityLog.campaign_id == campaign_id, ActivityLog.event == "nexlev_similar")).all()
        today = sum(1 for _, started in done if start <= started < end)
        if today >= settings.daily_nexlev_similar:
            return
        asked = {(data or {}).get("video_id") for data, _ in done}
        seed = db.execute(
            select(DiscoveredVideo.youtube_video_id, DiscoveredVideo.title).where(
                DiscoveredVideo.campaign_id == campaign_id, DiscoveredVideo.decision == Decision.SAVE,
                ~DiscoveredVideo.youtube_video_id.startswith(SUGGESTED_PREFIX),
                DiscoveredVideo.youtube_video_id.not_in(asked or {""}))
            .order_by(DiscoveredVideo.processed_at.desc().nulls_last()).limit(1)
        ).first()
        if seed is None:
            return
        seed_id, seed_title = seed
        try:
            infos = self.nexlev.similar_videos(seed_id, settings.results_per_query)  # type: ignore[union-attr]
        except (NexLevError, httpx.HTTPError) as exc:
            activity.record(db, "nexlev_error", f"NexLev similar videos unavailable, continuing without them: {exc}",
                            campaign_id=campaign_id, session_id=session_id, level="warning")
            db.commit()
            return
        ids = [v.video_id for v in infos]
        known = set(db.scalars(select(DiscoveredVideo.youtube_video_id).where(
            DiscoveredVideo.campaign_id == campaign_id, DiscoveredVideo.youtube_video_id.in_(ids)))) if ids else set()
        added = 0
        for info in infos:
            if info.video_id in known or info.video_id in sample_ids or added >= remaining:
                continue
            known.add(info.video_id)
            db.add(self._new_video(info, campaign_id, session_id, f"similar to '{seed_title}'", via="nexlev"))
            added += 1
        stats.discovered += added
        activity.record(db, "nexlev_similar", f"NexLev videos similar to saved '{seed_title}': {len(infos)} results, "
                        f"{added} new", campaign_id=campaign_id, session_id=session_id,
                        data={"video_id": seed_id, "results": len(infos), "new": added})
        db.commit()

    def _outlier_channel(self, db: Session, campaign_id: int) -> str | None:
        """A channel with a video Claude saved, whose breakout videos NexLev has
        not been asked for in the last week (most recently saved first)."""
        since = self.now() - timedelta(days=7)
        checked = {
            (a.data or {}).get("query")
            for a in db.scalars(select(ActivityLog).join(
                ResearchSession, ResearchSession.id == ActivityLog.session_id).where(
                ActivityLog.campaign_id == campaign_id, ActivityLog.event == "nexlev_search",
                ResearchSession.started_at >= since))
            if (a.data or {}).get("kind") == "outliers"
        }
        rows = db.execute(
            select(DiscoveredVideo.channel_id).where(
                DiscoveredVideo.campaign_id == campaign_id, DiscoveredVideo.decision == Decision.SAVE,
                DiscoveredVideo.channel_id.is_not(None))
            .order_by(DiscoveredVideo.processed_at.desc().nulls_last())
        ).scalars()
        return next((c for c in rows if c and c.startswith("UC") and c not in checked), None)

    def _new_video(self, info, campaign_id: int, session_id: int, query: str, *, app_rank: int | None = None,
                   via: str = "api") -> DiscoveredVideo:
        return DiscoveredVideo(
            campaign_id=campaign_id,
            session_id=session_id,
            youtube_video_id=info.video_id,
            url=info.url,
            title=info.title[:500],
            channel_id=info.channel_id,
            channel_title=info.channel_title,
            description=info.description,
            tags=info.tags,
            thumbnail_url=info.thumbnail_url,
            published_at=info.published_at,
            duration_seconds=info.duration_seconds,
            language=(getattr(info, "language", None) or "")[:16] or None,
            view_count=info.view_count,
            like_count=info.like_count,
            comment_count=info.comment_count,
            search_query=query[:500],
            app_search_rank=app_rank,
            discovered_via=via,
            discovered_at=self.now(),
        )

    def _app_lookups_today(self, db: Session, campaign_id: int, settings) -> int:
        start, end = local_day_bounds(settings, self.now())
        return db.scalar(
            select(func.count(ActivityLog.id)).where(
                ActivityLog.campaign_id == campaign_id, ActivityLog.event == "app_lookup",
                ActivityLog.created_at >= start, ActivityLog.created_at < end,
            )
        ) or 0

    def _lookup_app_video(self, title: str, channel: str | None):
        """Identify a video seen only in the app: search its exact title with the
        API (100 + 1 units) and accept only an exact title (and channel) match."""
        ids = self.youtube.search(title, 5, order="relevance")
        want_title, want_channel = normalize_title(title), normalize_title(channel or "")
        for info in self.youtube.get_videos(ids) if ids else []:
            if normalize_title(info.title) != want_title:
                continue
            if want_channel and normalize_title(info.channel_title or "") != want_channel:
                continue
            return info
        return None

    def _search_in_app(self, db: Session, campaign_id: int, session_id: int, query: str,
                       api_ids: list[str], settings, *, sample_ids: set[str], discover_left: int,
                       lookups_left: int, can_spend) -> tuple[bool, int, int]:
        """Search the same query in the YouTube app on the phone. The app's order
        is recorded on every result (it drives what is analysed first); videos
        seen only in the app are identified with the API, within a daily cap.
        Returns (device still usable, videos added, lookups used)."""
        try:
            found = search_in_app(self.device, query, max_results=settings.results_per_query,  # type: ignore[arg-type]
                                  sleep=self.sleep)
        except DeviceError as exc:
            self._mark_device(db, DeviceStatus.ERROR, str(exc))
            activity.record(db, "device_error", f"In-app search failed, continuing with API results: {exc}",
                            campaign_id=campaign_id, session_id=session_id, level="warning")
            db.commit()
            return False, 0, 0
        ranks = {}
        for r in found.results:
            ranks.setdefault(normalize_title(r.title), r.rank)
        rows = db.scalars(
            select(DiscoveredVideo).where(
                DiscoveredVideo.campaign_id == campaign_id, DiscoveredVideo.youtube_video_id.in_(api_ids)
            )
        ).all() if api_ids else []
        matched = 0
        for row in rows:
            rank = ranks.get(normalize_title(row.title))
            if rank is not None:
                matched += 1
                if row.app_search_rank is None or rank < row.app_search_rank:
                    row.app_search_rank = rank
        matched_titles = {normalize_title(r.title) for r in rows}
        app_only = [r for r in found.results if normalize_title(r.title) not in matched_titles]

        added = used = 0
        not_looked_up: list[str] = []
        for r in app_only:  # in the app's order
            # Already in this campaign under the same title (e.g. from an earlier search): no lookup needed.
            known = db.scalars(select(DiscoveredVideo).where(
                DiscoveredVideo.campaign_id == campaign_id, func.lower(DiscoveredVideo.title) == r.title.lower()[:500]
            )).first()
            if known is not None:
                if known.app_search_rank is None or r.rank < known.app_search_rank:
                    known.app_search_rank = r.rank
                continue
            if used >= lookups_left or added >= discover_left or not can_spend(101):
                not_looked_up.append(r.title)
                continue
            used += 1
            try:
                info = self._lookup_app_video(r.title, r.channel)
            except YouTubeQuotaExceeded:
                not_looked_up.append(r.title)
                lookups_left = used  # stop looking up
                continue
            except YouTubeError as exc:
                info = None
                log.warning("app lookup failed for %r: %s", r.title, exc)
            outcome = "not identified"
            if info is not None and info.video_id not in sample_ids and info.live_broadcast not in ("live", "upcoming"):
                existing = db.scalars(select(DiscoveredVideo).where(
                    DiscoveredVideo.campaign_id == campaign_id, DiscoveredVideo.youtube_video_id == info.video_id
                )).first()
                if existing is not None:
                    if existing.app_search_rank is None or r.rank < existing.app_search_rank:
                        existing.app_search_rank = r.rank
                    outcome = "already known"
                else:
                    db.add(self._new_video(info, campaign_id, session_id, query, app_rank=r.rank, via="app"))
                    added += 1
                    outcome = "added"
            activity.record(
                db, "app_lookup", f"Looked up app result #{r.rank} '{r.title}': {outcome}",
                campaign_id=campaign_id, session_id=session_id,
                data={"title": r.title, "channel": r.channel, "rank": r.rank,
                      "video_id": info.video_id if info else None, "outcome": outcome},
            )

        activity.record(
            db, "app_search",
            f"Searched '{found.query}' in the YouTube app: {len(found.results)} results read, "
            f"{matched} matched API results, {added} more added from the app"
            + ("" if found.results or not found.notes else f" ({'; '.join(found.notes[:2])})"),
            campaign_id=campaign_id, session_id=session_id,
            level="info" if found.results else "warning",
            data={"query": found.query, "results": len(found.results), "matched": matched,
                  "added_from_app": added, "lookups": used,
                  "not_looked_up": not_looked_up[:15], "notes": found.notes[:10]},
        )
        db.commit()
        return True, added, used

    # Step C (selection) ----------------------------------------------------
    def _triage(self, campaign_id: int, session_id: int, stats: SessionStats) -> None:
        with self.sm() as db:
            campaign = db.get(Campaign, campaign_id)
            assert campaign is not None
            candidates = db.scalars(
                select(DiscoveredVideo)
                .where(DiscoveredVideo.campaign_id == campaign_id, DiscoveredVideo.status == VideoStatus.DISCOVERED)
                .order_by(DiscoveredVideo.app_search_rank.asc().nulls_last(), DiscoveredVideo.discovered_at.desc())
                .limit(TRIAGE_BATCH)
            ).all()
            candidates = self._apply_filters(db, candidates, campaign.settings, campaign_id, session_id, stats)
            if not candidates:
                db.commit()
                return
            self._check_running(db, campaign)
            result = self.brain.triage(self._context(db, campaign), [_review_from_row(v) for v in candidates])
            by_id = {item.video_id: item for item in result.items}
            threshold = campaign.settings.min_relevance_to_analyse
            selected = 0
            for video in candidates:
                item = by_id.get(video.youtube_video_id)
                if item is None:
                    continue  # stays DISCOVERED and is triaged again next session
                score = _clamp(item.relevance_score, 0, 100)
                video.relevance_score = score
                video.triage_reason = item.reason
                if item.worth_deeper_look and (score or 0) >= threshold:
                    video.status = VideoStatus.SELECTED
                    selected += 1
                else:
                    video.status = VideoStatus.SKIPPED
                    video.decision = Decision.SKIP
                    video.processed_at = self.now()
                    db.add(
                        VideoAnalysis(
                            video_id=video.id,
                            campaign_id=campaign_id,
                            session_id=session_id,
                            stage="triage",
                            decision=Decision.SKIP,
                            relevance_score=round((score or 0) / 10),
                            explanation=f"Skipped at triage (relevance {score}/100): {item.reason}",
                            model=self.brain.model,
                            created_at=self.now(),
                        )
                    )
                    stats.skipped += 1
            activity.record(
                db, "triage", f"Triaged {len(candidates)} videos: {selected} selected for analysis",
                campaign_id=campaign_id, session_id=session_id,
            )
            db.commit()

    def _apply_filters(self, db: Session, videos: list, settings, campaign_id: int, session_id: int,
                       stats: SessionStats) -> list:
        """Skip the videos the campaign's filters rule out (Shorts, non-English)
        before Claude or the phone spends anything on them."""
        kept, skipped = [], []
        for video in videos:
            reason = skip_reason(settings, title=video.title, description=video.description, tags=video.tags,
                                 duration_seconds=video.duration_seconds, language=video.language)
            if reason is None:
                kept.append(video)
                continue
            video.status = VideoStatus.SKIPPED
            video.decision = Decision.SKIP
            video.processed_at = self.now()
            video.triage_reason = f"Skipped by the campaign's filters: {reason}"
            stats.skipped += 1
            skipped.append(f"'{video.title[:60]}' ({reason})")
        if skipped:
            activity.record(db, "filtered", f"Skipped {len(skipped)} video(s) by the campaign's filters: "
                            + "; ".join(skipped[:5]) + (" …" if len(skipped) > 5 else ""),
                            campaign_id=campaign_id, session_id=session_id)
        return kept

    # Steps C + D -----------------------------------------------------------
    def _analyse(self, campaign_id: int, session_id: int, stats: SessionStats) -> None:
        with self.sm() as db:
            campaign = db.get(Campaign, campaign_id)
            assert campaign is not None
            settings = campaign.settings
            usage = daily_usage(db, campaign_id, settings, self.now())
            budget = min(settings.analyses_per_session, settings.daily_analysis_limit - usage.analysed)
            watch_budget = settings.daily_watch_limit - usage.watched
            if budget <= 0:
                return
            videos = db.scalars(
                select(DiscoveredVideo)
                .where(DiscoveredVideo.campaign_id == campaign_id, DiscoveredVideo.status == VideoStatus.SELECTED)
                # The app's own order comes first; then Claude's relevance score.
                .order_by(
                    DiscoveredVideo.app_search_rank.asc().nulls_last(),
                    DiscoveredVideo.relevance_score.desc().nulls_last(),
                    DiscoveredVideo.discovered_at.desc(),
                )
                .limit(budget)
            ).all()
            # Picked before the campaign's filters were turned on.
            videos = self._apply_filters(db, videos, settings, campaign_id, session_id, stats)
            ctx = self._context(db, campaign)
            # None = not checked yet. The phone is only checked (and, with
            # DeviceFarm power, started) when a video actually qualifies.
            device_ok: bool | None = None if (settings.watch_enabled and self.device is not None) else False
            max_watch = settings.max_video_minutes_to_watch * 60

            ads = AdPolicy(skip_after_seconds=settings.ad_skip_after_seconds,
                           watch_in_full_per_10=settings.ads_watched_in_full_per_10)
            for video in videos:
                self._check_running(db, campaign)
                frames: list[Frame] = []
                watched_seconds = 0
                device_transcript: str | None = None
                if (
                    device_ok is not False
                    and watch_budget > 0
                    and (video.duration_seconds or 0) <= max_watch
                    and (window := self._watch_window(settings, video.duration_seconds)) <= self._time_left()
                    and (device_ok := self._device_ready(db) if device_ok is None else device_ok)
                ):
                    # Watching takes up to an hour: end the database transaction
                    # first so no table stays locked meanwhile (migrations, the API).
                    db.commit()
                    try:
                        watch = watch_and_capture(
                            self.device,  # type: ignore[arg-type]
                            watch_url(video.youtube_video_id),
                            window,
                            settings.frames_per_video,
                            video.duration_seconds,
                            navigate=settings.device_navigation_enabled,
                            read_transcript=settings.device_read_transcript,
                            open_from=(video.search_query, video.title)
                            if settings.device_search_enabled and video.app_search_rank and video.search_query
                            else None,
                            sleep=self.sleep,
                            ads=ads,
                        )
                        frames = watch.frames
                        watched_seconds = watch.watched_seconds
                        device_transcript = watch.transcript
                        watch_budget -= 1
                        self._watch_time_left -= window
                        activity.record(
                            db, "watched", f"Watched '{video.title}' on device for ~{watched_seconds}s: "
                            f"{watch.summary()}" + _transcript_reason(watch), campaign_id=campaign_id, session_id=session_id,
                            data={"notes": watch.notes[:10], "ads_skipped": watch.ads_skipped},
                        )
                    except DeviceError as exc:
                        device_ok = False
                        self._mark_device(db, DeviceStatus.ERROR, str(exc))
                        activity.record(db, "device_error", f"Playback failed, continuing without device: {exc}",
                                        campaign_id=campaign_id, session_id=session_id, level="warning")
                transcript = (None if is_suggested_id(video.youtube_video_id)
                              else self._transcript(video.youtube_video_id)) or device_transcript
                recent = self._recent_research(db, campaign_id)
                review = _review_from_row(video, transcript)
                if settings.comment_drafts_enabled and video.comment_count != 0 and not is_suggested_id(video.youtube_video_id):
                    try:
                        review.top_comments = self.youtube.top_comments(video.youtube_video_id, 20)
                    except YouTubeError as exc:
                        activity.record(db, "comments_unavailable", f"Could not read comments on '{video.title}': {exc}",
                                        campaign_id=campaign_id, session_id=session_id, level="warning")
                self._evaluate_and_record(db, ctx, video, review, frames, watched_seconds, recent,
                                          settings.comment_drafts_enabled, campaign_id, session_id, stats)

    def _evaluate_and_record(self, db: Session, ctx: NicheContext, video: DiscoveredVideo, review: VideoForReview,
                             frames: list[Frame], watched_seconds: int, recent: list[str], allow_drafts: bool,
                             campaign_id: int, session_id: int, stats: SessionStats) -> None:
        """Ask Claude for the decision on one video and store it (analysis,
        status, comment draft, activity), then commit."""
        try:
            d = self.brain.evaluate(ctx, review, frames, recent, allow_drafts)
        except ClaudeRefusal as exc:
            video.status = VideoStatus.ERROR
            video.error = str(exc)
            activity.record(db, "analysis_refused", f"'{video.title}': {exc}", campaign_id=campaign_id,
                            session_id=session_id, level="warning")
            db.commit()
            return

        decision = Decision(d.decision)
        analysis = VideoAnalysis(
            video_id=video.id,
            campaign_id=campaign_id,
            session_id=session_id,
            stage="full",
            decision=decision,
            relevance_score=_clamp(d.relevance_score, 0, 10),
            quality_score=_clamp(d.quality_score, 0, 10),
            similarity_score=_clamp(d.similarity_score, 0, 10),
            audience_interest_score=_clamp(d.audience_interest_score, 0, 10),
            novelty_score=_clamp(d.novelty_score, 0, 10),
            offers_something_new=d.offers_something_new,
            deserves_further_analysis=d.deserves_further_analysis,
            explanation=d.explanation,
            summary=d.summary,
            key_topics=d.key_topics,
            discussion_points=d.discussion_points,
            insights=d.insights,
            watched_on_device=bool(frames),
            watch_seconds=watched_seconds,
            frames_analysed=len(frames),
            watch_notes=d.watch_notes,
            model=self.brain.model,
            created_at=self.now(),
        )
        db.add(analysis)
        db.flush()
        video.decision = decision
        video.status = VideoStatus.SKIPPED if decision == Decision.SKIP else VideoStatus.ANALYSED
        video.processed_at = self.now()
        stats.analysed += 1
        stats.watched += 1 if frames else 0
        if decision == Decision.SAVE:
            stats.saved += 1
        if decision == Decision.SKIP:
            stats.skipped += 1
        if decision == Decision.COMMENT_DRAFT and d.comment_draft and allow_drafts:
            db.add(
                CommentDraft(
                    campaign_id=campaign_id,
                    video_id=video.id,
                    analysis_id=analysis.id,
                    text=d.comment_draft.strip(),
                    rationale=d.comment_rationale,
                    created_at=self.now(),
                )
            )
            stats.drafts += 1
        activity.record(
            db, "decision", f"{decision.value}: '{video.title}' — {d.explanation[:300]}",
            campaign_id=campaign_id, session_id=session_id,
            data={"video_id": video.youtube_video_id, "decision": decision.value},
        )
        db.commit()

    # Suggestions mode -----------------------------------------------------
    def _follow_suggestions(self, campaign_id: int, session_id: int, stats: SessionStats) -> None:
        """The YouTube quota budget is used up: keep researching on the phone
        by following the videos YouTube suggests under a video (no quota).
        Start from the campaign's best recent video, read the suggestions
        under it, let Claude pick the most relevant one, tap it, watch it,
        decide, and continue from there. Videos found this way are stored
        under a temporary id until the API identifies them."""
        with self.sm() as db:
            campaign = db.get(Campaign, campaign_id)
            assert campaign is not None
            settings = campaign.settings
            wanted = (self._quota_out and settings.suggestions_when_quota_out) or settings.suggestions_every_session
            if not (wanted and settings.watch_enabled and self.device is not None):
                return
            usage = daily_usage(db, campaign_id, settings, self.now())
            hops = min(
                settings.analyses_per_session - stats.analysed,
                settings.daily_analysis_limit - usage.analysed,
                settings.daily_watch_limit - usage.watched,
                settings.daily_discovery_limit - usage.discovered,
            )
            if hops <= 0:
                activity.record(db, "suggestions", "Suggestions mode: nothing left to do this session "
                                "(analysis, watch or discovery limit reached)", campaign_id=campaign_id,
                                session_id=session_id)
                db.commit()
                return
            seeds = self._suggestion_seeds(db, campaign_id)
            if not seeds:
                activity.record(db, "suggestions", "Suggestions mode: no analysed video to start from yet",
                                campaign_id=campaign_id, session_id=session_id, level="warning")
                db.commit()
                return
            if not self._device_ready(db):
                db.commit()
                return
            seed_id, current = seeds.pop(0)
            ctx = self._context(db, campaign)
            known = {normalize_title(t) for t in db.scalars(
                select(DiscoveredVideo.title).where(DiscoveredVideo.campaign_id == campaign_id))}
            known |= {normalize_title(t or "") for t in db.scalars(
                select(SampleVideo.title).where(SampleVideo.campaign_id == campaign_id))}
            threshold = settings.min_relevance_to_analyse
            why = "YouTube quota budget used up" if self._quota_out else "Suggestions every session"
            finder = self._nexlev_finder()
            activity.record(db, "suggestions", f"{why}: following YouTube's suggestions on the phone, starting "
                            f"under '{current}'" + (" (each pick is identified with NexLev before the tap)"
                                                    if finder else ""), campaign_id=campaign_id,
                            session_id=session_id)
            known_ids = set(db.scalars(select(DiscoveredVideo.youtube_video_id).where(
                DiscoveredVideo.campaign_id == campaign_id)))
            known_ids |= set(db.scalars(select(SampleVideo.youtube_video_id).where(
                SampleVideo.campaign_id == campaign_id)))
            db.commit()

            device = self.device
            nav = WatchResult()
            ads = AdPolicy(skip_after_seconds=settings.ad_skip_after_seconds,
                           watch_in_full_per_10=settings.ads_watched_in_full_per_10)
            missed_taps = 0
            try:
                def open_start(video_id: str) -> None:
                    try:
                        device.open_video(watch_url(video_id))
                    except DeviceError:
                        device.open_app(getattr(device, "youtube_package", None) or "com.google.android.youtube")
                        self.sleep(3)
                        device.open_video(watch_url(video_id))
                    self.sleep(6)
                    if settings.device_navigation_enabled:
                        wait_out_ads(device, nav, self.sleep, ads=ads)
                    device.pause_playback()

                def next_start(note: str) -> bool:
                    """Nothing to follow here: start again under the next video, if any."""
                    nonlocal seed_id, current
                    if not seeds:
                        activity.record(db, "suggestions", f"{note}; stopping", campaign_id=campaign_id,
                                        session_id=session_id)
                        return False
                    seed_id, current = seeds.pop(0)
                    activity.record(db, "suggestions", f"{note}; starting again under '{current}'",
                                    campaign_id=campaign_id, session_id=session_id)
                    db.commit()
                    open_start(seed_id)
                    return True

                open_start(seed_id)
                while hops > 0:
                    self._check_running(db, campaign)
                    if settings.device_navigation_enabled:
                        wait_out_ads(device, nav, self.sleep, ads=ads)  # e.g. an ad after the last video
                    # Long videos stay in: with no YouTube data for a suggestion, playing
                    # part of it (up to the watch limit) is the only evidence there is.
                    read = read_suggestions(device, nav, self.sleep, pages=SUGGESTION_PAGES,
                                            reader=self.brain.read_suggestion_cards)
                    fresh = [c for c in read if normalize_title(c.title) not in known]
                    cards = [c for c in fresh if skip_reason(settings, title=c.title,
                                                              duration_seconds=c.duration_seconds) is None]
                    for c in fresh:
                        if c not in cards:
                            known.add(normalize_title(c.title))  # filtered out: never offered again
                    if not cards:
                        why = (f"{len(fresh)} new, all ruled out by the campaign's filters (Shorts / non-English)"
                               if fresh else f"{len(read)} read, all already seen" if read
                               else "no video cards could be read under the player")
                        note = f"No new suggestions under '{current}' to follow ({why})" + (
                            f"; {'; '.join(nav.notes[-2:])}" if nav.notes else "")
                        if next_start(note):
                            continue
                        break
                    by_id = {suggested_id(c.title, c.channel): c for c in cards}
                    reviews = [VideoForReview(
                        video_id=vid, title=c.title, channel_title=c.channel, description=_card_note(c), tags=[],
                        published_at=None, duration_seconds=c.duration_seconds, view_count=c.views,
                        like_count=None, comment_count=None, app_search_rank=c.rank,
                    ) for vid, c in by_id.items()]
                    triage = self.brain.triage(ctx, reviews)
                    ranked = sorted(
                        ((_clamp(i.relevance_score, 0, 100) or 0, i) for i in triage.items
                         if i.video_id in by_id and i.worth_deeper_look),
                        key=lambda t: -t[0])
                    best, info, ruled_out = None, None, []
                    for score, i in ranked:
                        if score < threshold:
                            break
                        if finder is None or len(ruled_out) >= SUGGESTION_LOOKUPS_PER_PICK:
                            best = (score, i)
                            break
                        c = by_id[i.video_id]
                        found = self._identify_card(finder, c, session_id, campaign_id, db)
                        if found is False:  # NexLev unavailable: carry on without it
                            finder = None
                            best = (score, i)
                            break
                        if found is not None:
                            why_not = ("already in this campaign" if found.video_id in known_ids
                                       else skip_reason(settings, title=found.title, description=found.description,
                                                        duration_seconds=found.duration_seconds))
                            if why_not:
                                known.add(normalize_title(c.title))
                                ruled_out.append(f"'{c.title}' ({why_not})")
                                continue
                        best, info = (score, i), found
                        break
                    if ruled_out:
                        activity.record(db, "suggestions", "Not tapped after the NexLev check: " + "; ".join(ruled_out),
                                        campaign_id=campaign_id, session_id=session_id)
                    if best is None:
                        top = ranked[0][0] if ranked else 0
                        note = (f"None of the {len(cards)} suggestions under '{current}' "
                                f"is relevant enough (best {top}/100, minimum {threshold})") if not ruled_out else (
                            f"No usable suggestion left under '{current}' after the NexLev check")
                        if next_start(note):
                            continue
                        break
                    score, item = best
                    card = by_id[item.video_id]
                    window = self._watch_window(settings, card.duration_seconds)
                    if card.duration_seconds:
                        # Stop before the end: at the end YouTube autoplays the next
                        # video and the suggestions under this one are gone.
                        window = max(30, min(window, card.duration_seconds - SUGGESTION_END_MARGIN_S))
                    if window > self._time_left():
                        activity.record(db, "suggestions", "Session watching time used up; stopping suggestions",
                                        campaign_id=campaign_id, session_id=session_id)
                        break
                    known.add(normalize_title(card.title))
                    if not tap_suggestion(device, card.title, nav, self.sleep, pages=SUGGESTION_PAGES + 2,
                                           reader=self.brain.read_suggestion_cards, ads=ads):
                        missed_taps += 1
                        if not on_watch_page(device):
                            activity.record(db, "suggestions", f"The phone left the video page ({nav.notes[-1:]}); "
                                            "stopping", campaign_id=campaign_id, session_id=session_id,
                                            level="warning")
                            break
                        if missed_taps >= 3:
                            activity.record(db, "suggestions", f"Could not open suggestions ({nav.notes[-1:]}); "
                                            "stopping", campaign_id=campaign_id, session_id=session_id,
                                            level="warning")
                            break
                        continue
                    if info is not None:
                        known_ids.add(info.video_id)
                        video = self._new_video(info, campaign_id, session_id, f"suggested under '{current}'",
                                                via="suggested")
                        video.channel_title = video.channel_title or card.channel
                        video.duration_seconds = video.duration_seconds or card.duration_seconds
                        video.relevance_score, video.triage_reason = score, item.reason
                        video.status = VideoStatus.SELECTED
                    else:
                        video = None
                    video = video or DiscoveredVideo(
                        campaign_id=campaign_id,
                        session_id=session_id,
                        youtube_video_id=item.video_id,
                        url="https://www.youtube.com/results?search_query=" + quote_plus(card.title)[:440],
                        title=card.title[:500],
                        channel_title=card.channel,
                        description=_card_note(card),
                        tags=[],
                        duration_seconds=card.duration_seconds,
                        view_count=card.views,
                        search_query=f"suggested under '{current}'"[:500],
                        discovered_via="suggested",
                        discovered_at=self.now(),
                        relevance_score=score,
                        triage_reason=item.reason,
                        status=VideoStatus.SELECTED,
                    )
                    db.add(video)
                    stats.discovered += 1
                    # Watching takes a while: no transaction stays open meanwhile.
                    db.commit()
                    watch = watch_and_capture(
                        device, "", window, settings.frames_per_video, card.duration_seconds,
                        navigate=settings.device_navigation_enabled,
                        read_transcript=settings.device_read_transcript,
                        sleep=self.sleep, ads=ads, already_open=True, keep_page=True,
                    )
                    hops -= 1
                    self._watch_time_left -= window
                    activity.record(
                        db, "watched", f"Watched suggested video '{card.title}' on device for "
                        f"~{watch.watched_seconds}s: {watch.summary()}" + _transcript_reason(watch),
                        campaign_id=campaign_id, session_id=session_id,
                        data={"notes": watch.notes[:10], "suggested_under": current, "relevance": score},
                    )
                    identified = not is_suggested_id(video.youtube_video_id)
                    transcript = (self._transcript(video.youtube_video_id) if identified else None) or watch.transcript
                    review = _review_from_row(video, transcript)
                    # Comment drafts only for identified videos: a comment can only
                    # be posted once the video's real id is known.
                    self._evaluate_and_record(db, ctx, video, review, watch.frames, watch.watched_seconds,
                                              self._recent_research(db, campaign_id),
                                              settings.comment_drafts_enabled and identified
                                              and video.comment_count != 0,
                                              campaign_id, session_id, stats)
                    current = card.title
            except DeviceError as exc:
                self._mark_device(db, DeviceStatus.ERROR, str(exc))
                activity.record(db, "device_error", f"Suggestions mode stopped: {exc}", campaign_id=campaign_id,
                                session_id=session_id, level="warning")
                db.commit()
            finally:
                db.commit()  # the note on why it stopped
                try:
                    device.stop_playback()
                except DeviceError:
                    pass

    def _nexlev_finder(self):
        """NexLev, if it is set up, to identify suggested videos (1 request each)."""
        finder = self.nexlev or getattr(self.youtube, "nexlev", None)
        return finder if finder is not None and hasattr(finder, "search") else None

    def _identify_card(self, finder, card: SuggestionCard, session_id: int, campaign_id: int, db: Session):
        """The real video behind a suggestion card: a NexLev search for its exact
        title, accepted only on the same title (and channel). None if not found,
        False if NexLev cannot be used."""
        try:
            results = finder.search(card.title, 10, recent=False)
        except (NexLevError, httpx.HTTPError) as exc:
            activity.record(db, "nexlev_error", f"NexLev could not identify suggestions, continuing without it: {exc}",
                            campaign_id=campaign_id, session_id=session_id, level="warning")
            db.commit()
            return False
        want_title, want_channel = normalize_title(card.title), normalize_title(card.channel or "")
        for info in results:
            if normalize_title(info.title) != want_title:
                continue
            if want_channel and info.channel_title and normalize_title(info.channel_title) != want_channel:
                continue
            return info
        return None

    def _suggestion_seeds(self, db: Session, campaign_id: int, limit: int = 4) -> list[tuple[str, str]]:
        """(video id, title) pairs to start from, best first: the latest saved
        videos, then the latest analysed ones, then the sample (real YouTube
        ids only). When one start has no new suggestions left, the next is used."""
        seeds: list[tuple[str, str]] = []
        for decisions in ([Decision.SAVE], [Decision.SAVE, Decision.ANALYSE, Decision.COMMENT_DRAFT]):
            rows = db.execute(
                select(DiscoveredVideo.youtube_video_id, DiscoveredVideo.title)
                .where(DiscoveredVideo.campaign_id == campaign_id, DiscoveredVideo.decision.in_(decisions),
                       ~DiscoveredVideo.youtube_video_id.startswith(SUGGESTED_PREFIX))
                .order_by(DiscoveredVideo.processed_at.desc().nulls_last())
                .limit(limit)
            ).all()
            seeds += [(r[0], r[1]) for r in rows]
        sample = db.execute(
            select(SampleVideo.youtube_video_id, SampleVideo.title)
            .where(SampleVideo.campaign_id == campaign_id).order_by(SampleVideo.id.desc()).limit(1)
        ).first()
        if sample:
            seeds.append((sample[0], sample[1] or sample[0]))
        unique: list[tuple[str, str]] = []
        for seed in seeds:
            if seed[0] not in {u[0] for u in unique}:
                unique.append(seed)
        return unique[:limit]

    def _identify_suggested(self, db: Session, campaign_id: int, session_id: int, lookups_left: int,
                            can_spend) -> int:
        """Find the real YouTube id (and exact stats) of videos found through
        suggestions, within the daily app-lookup cap and the quota budget."""
        rows = db.scalars(
            select(DiscoveredVideo).where(
                DiscoveredVideo.campaign_id == campaign_id, DiscoveredVideo.discovered_via == "suggested",
                DiscoveredVideo.youtube_video_id.startswith(SUGGESTED_PREFIX), DiscoveredVideo.error.is_(None),
            ).order_by(DiscoveredVideo.discovered_at).limit(max(0, lookups_left))
        ).all()
        used = 0
        for row in rows:
            if not can_spend(101):
                break
            used += 1
            try:
                info = self._lookup_app_video(row.title, row.channel_title)
            except YouTubeQuotaExceeded:
                break
            except YouTubeError as exc:
                log.warning("identifying suggested video %r failed: %s", row.title, exc)
                continue
            if info is None:
                outcome = "not identified"
                row.error = "Could not identify this suggested video with the YouTube API"
            elif db.scalars(select(DiscoveredVideo.id).where(
                    DiscoveredVideo.campaign_id == campaign_id,
                    DiscoveredVideo.youtube_video_id == info.video_id)).first() is not None:
                outcome = "already in this campaign"
                row.error = f"Same video as {info.video_id}, already in this campaign"
            else:
                outcome = "identified"
                row.youtube_video_id = info.video_id
                row.url = info.url
                row.channel_id = info.channel_id
                row.channel_title = info.channel_title or row.channel_title
                row.description = info.description
                row.tags = info.tags
                row.thumbnail_url = info.thumbnail_url
                row.published_at = info.published_at
                row.duration_seconds = info.duration_seconds or row.duration_seconds
                row.view_count = info.view_count
                row.like_count = info.like_count
                row.comment_count = info.comment_count
            activity.record(
                db, "app_lookup", f"Looked up suggested video '{row.title}': {outcome}",
                campaign_id=campaign_id, session_id=session_id,
                data={"title": row.title, "channel": row.channel_title, "outcome": outcome,
                      "video_id": info.video_id if info else None},
            )
            db.commit()
        return used

    def _recent_research(self, db: Session, campaign_id: int) -> list[str]:
        rows = db.execute(
            select(DiscoveredVideo.title, VideoAnalysis.decision, VideoAnalysis.summary)
            .join(VideoAnalysis, VideoAnalysis.video_id == DiscoveredVideo.id)
            .where(VideoAnalysis.campaign_id == campaign_id, VideoAnalysis.stage == "full")
            .order_by(VideoAnalysis.created_at.desc())
            .limit(20)
        ).all()
        return [f"[{dec.value}] {title}: {(summary or '')[:200]}" for title, dec, summary in rows]

    # Device helpers --------------------------------------------------------
    @staticmethod
    def _watch_window(settings, duration_seconds: int | None) -> int:
        if settings.watch_full_video and duration_seconds:
            return min(duration_seconds, settings.max_video_minutes_to_watch * 60)
        return settings.watch_seconds_per_video

    def _device_ready(self, db: Session) -> bool:
        assert self.device is not None
        try:
            info = self.device.status()
            if not info.connected:
                info = self.device.connect()
        except DeviceError as exc:
            self._mark_device(db, DeviceStatus.DISCONNECTED, str(exc))
            return False
        if info.connected:
            self._mark_device(db, DeviceStatus.CONNECTED, None, info.model, info.android_version)
            return True
        self._mark_device(db, DeviceStatus.DISCONNECTED, info.detail)
        return False

    def _mark_device(
        self, db: Session, status: DeviceStatus, error: str | None, model: str | None = None, version: str | None = None
    ) -> None:
        dev = db.scalars(select(DeviceConnection).order_by(DeviceConnection.id)).first()
        if dev is None:
            return
        dev.status = status
        dev.last_checked_at = self.now()
        dev.last_error = error
        if status == DeviceStatus.CONNECTED:
            dev.last_seen_at = self.now()
            dev.model = model or dev.model
            dev.android_version = version or dev.android_version
        db.flush()
