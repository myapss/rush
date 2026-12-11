"""Operating-hours and daily-limit logic (pure functions where possible)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AgentSettings, DiscoveredVideo, ResearchSession, VideoAnalysis


def _tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def within_operating_hours(settings: AgentSettings, now: datetime) -> bool:
    local = now.astimezone(_tz(settings.timezone))
    if local.weekday() not in (settings.operating_days or []):
        return False
    start, end = settings.operating_start_hour % 24, settings.operating_end_hour % 24
    if start == end:
        return True
    hour = local.hour
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end  # window crosses midnight


def local_day_bounds(settings: AgentSettings, now: datetime) -> tuple[datetime, datetime]:
    tz = _tz(settings.timezone)
    local = now.astimezone(tz)
    start = datetime.combine(local.date(), time.min, tzinfo=tz)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


@dataclass
class DailyUsage:
    sessions: int
    discovered: int
    analysed: int
    watched: int
    youtube_units: int

    def as_dict(self) -> dict[str, int]:
        return self.__dict__.copy()


def daily_usage(db: Session, campaign_id: int, settings: AgentSettings, now: datetime) -> DailyUsage:
    start, end = local_day_bounds(settings, now)
    sess = db.execute(
        select(
            func.count(ResearchSession.id),
            func.coalesce(func.sum(ResearchSession.youtube_quota_units), 0),
        ).where(
            ResearchSession.campaign_id == campaign_id,
            ResearchSession.started_at >= start,
            ResearchSession.started_at < end,
        )
    ).one()
    discovered = db.scalar(
        select(func.count(DiscoveredVideo.id)).where(
            DiscoveredVideo.campaign_id == campaign_id,
            DiscoveredVideo.discovered_at >= start,
            DiscoveredVideo.discovered_at < end,
        )
    )
    analysed, watched = db.execute(
        select(
            func.count(VideoAnalysis.id),
            func.count(VideoAnalysis.id).filter(VideoAnalysis.watched_on_device.is_(True)),
        ).where(
            VideoAnalysis.campaign_id == campaign_id,
            VideoAnalysis.stage == "full",
            VideoAnalysis.created_at >= start,
            VideoAnalysis.created_at < end,
        )
    ).one()
    return DailyUsage(
        sessions=int(sess[0]),
        discovered=int(discovered or 0),
        analysed=int(analysed or 0),
        watched=int(watched or 0),
        youtube_units=int(sess[1] or 0),
    )


def can_discover(usage: DailyUsage, settings: AgentSettings) -> bool:
    # A discovery round needs at least one search.list call (100 units).
    return (
        usage.discovered < settings.daily_discovery_limit
        and usage.youtube_units + 100 <= settings.daily_youtube_quota_units
    )


def can_follow_suggestions(usage: DailyUsage, settings: AgentSettings) -> bool:
    """Suggestions mode: with the quota budget used up, the phone keeps
    researching from YouTube's suggestions (no quota), within the discovery
    and watch limits."""
    return (
        settings.suggestions_when_quota_out
        and settings.watch_enabled
        and usage.discovered < settings.daily_discovery_limit
        and usage.watched < settings.daily_watch_limit
    )


def limit_reached(usage: DailyUsage, settings: AgentSettings, pending_candidates: int) -> str | None:
    """Return a human-readable reason if a limit that blocks a new session is reached."""
    if usage.sessions >= settings.daily_session_limit:
        return f"daily session limit reached ({usage.sessions}/{settings.daily_session_limit})"
    if usage.analysed >= settings.daily_analysis_limit:
        return f"daily analysis limit reached ({usage.analysed}/{settings.daily_analysis_limit})"
    if not can_discover(usage, settings) and pending_candidates == 0 and not can_follow_suggestions(usage, settings):
        return "daily discovery limit / YouTube quota budget reached and no videos are waiting for analysis"
    return None
