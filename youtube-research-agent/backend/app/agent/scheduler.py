"""Decides, on every scheduler tick, which campaign (if any) should start a session."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agent import activity
from app.agent.schedule import daily_usage, limit_reached, within_operating_hours
from app.config import get_settings
from app.models import (
    AgentState,
    Campaign,
    CampaignStatus,
    DiscoveredVideo,
    ResearchSession,
    SampleVideo,
    SessionStatus,
    VideoStatus,
)


def _set_state(db: Session, campaign: Campaign, state: AgentState, detail: str | None) -> None:
    if campaign.agent_state != state:
        activity.record(
            db, "agent_state", f"Agent state: {state.value}" + (f" ({detail})" if detail else ""),
            campaign_id=campaign.id,
        )
    campaign.agent_state = state
    campaign.agent_state_detail = detail


def abort_stale_sessions(db: Session, now: datetime) -> int:
    cutoff = now - timedelta(minutes=get_settings().session_stale_after_minutes)
    stale = db.scalars(
        select(ResearchSession).where(
            ResearchSession.status == SessionStatus.RUNNING, ResearchSession.started_at < cutoff
        )
    ).all()
    for s in stale:
        s.status = SessionStatus.ABORTED
        s.finished_at = now
        s.error = "Session exceeded the stale timeout (worker restart or crash); marked aborted"
        activity.record(db, "session_aborted", s.error, campaign_id=s.campaign_id, session_id=s.id, level="warning")
    return len(stale)


def campaigns_due(db: Session, now: datetime, max_parallel: int = 1) -> list[int]:
    """Update each running campaign's agent_state and return campaigns due for a session,
    longest-waiting first. At most `max_parallel` sessions run at once (one per phone)."""
    abort_stale_sessions(db, now)
    due: list[tuple[datetime, int]] = []
    campaigns = db.scalars(select(Campaign).where(Campaign.status == CampaignStatus.RUNNING)).all()
    any_running = db.scalar(
        select(func.count(ResearchSession.id)).where(ResearchSession.status == SessionStatus.RUNNING)
    )
    for c in campaigns:
        s = c.settings
        running = db.scalar(
            select(func.count(ResearchSession.id)).where(
                ResearchSession.campaign_id == c.id, ResearchSession.status == SessionStatus.RUNNING
            )
        )
        if running:
            _set_state(db, c, AgentState.RESEARCHING, "Research session in progress")
            continue
        if not within_operating_hours(s, now):
            _set_state(db, c, AgentState.OUTSIDE_HOURS,
                       f"Operating hours {s.operating_start_hour:02d}:00-{s.operating_end_hour:02d}:00 {s.timezone}")
            continue
        pending_samples = db.scalar(
            select(func.count(SampleVideo.id)).where(SampleVideo.campaign_id == c.id, SampleVideo.status.in_(["pending", "failed"]))
        )
        if not c.search_queries and not pending_samples:
            _set_state(db, c, AgentState.NEEDS_SAMPLE, "Submit a sample video to begin")
            continue
        usage = daily_usage(db, c.id, s, now)
        pending = db.scalar(
            select(func.count(DiscoveredVideo.id)).where(
                DiscoveredVideo.campaign_id == c.id,
                DiscoveredVideo.status.in_([VideoStatus.DISCOVERED, VideoStatus.SELECTED]),
            )
        ) or 0
        reason = limit_reached(usage, s, pending)
        if reason:
            _set_state(db, c, AgentState.DAILY_LIMIT, f"Paused until tomorrow: {reason}")
            continue
        if c.last_session_finished_at is not None:
            next_at = c.last_session_finished_at + timedelta(minutes=s.session_interval_minutes)
            if now < next_at:
                if c.agent_state != AgentState.ERROR:
                    _set_state(db, c, AgentState.WAITING, f"Next session at {next_at.isoformat(timespec='minutes')}")
                continue
        if (any_running or 0) >= max(1, max_parallel):
            _set_state(db, c, AgentState.WAITING, "Waiting for a phone (another session is running)")
            continue
        due.append((c.last_session_finished_at or c.created_at, c.id))
    due.sort()
    return [cid for _, cid in due]
