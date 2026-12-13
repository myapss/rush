"""Database schema.

Tables: users, device_connections, research_campaigns, agent_settings,
sample_videos, discovered_videos, video_analyses, comment_drafts,
research_sessions, activity_logs.
"""

from __future__ import annotations

import enum
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _enum(cls: type[enum.Enum], name: str) -> Enum:
    return Enum(cls, name=name, native_enum=False, length=32, values_callable=lambda e: [m.value for m in e])


class CampaignStatus(str, enum.Enum):
    IDLE = "idle"  # created, never started
    RUNNING = "running"  # scheduler may start sessions
    PAUSED = "paused"  # temporarily halted; resume continues
    STOPPED = "stopped"  # halted; start begins again


class AgentState(str, enum.Enum):
    """Finer-grained runtime state, maintained by the scheduler."""

    INACTIVE = "inactive"
    WAITING = "waiting_for_next_session"
    RESEARCHING = "researching"
    OUTSIDE_HOURS = "outside_operating_hours"
    DAILY_LIMIT = "daily_limit_reached"
    QUOTA_EXHAUSTED = "youtube_quota_exhausted"
    NEEDS_SAMPLE = "needs_sample"
    ERROR = "error"


class Decision(str, enum.Enum):
    SAVE = "SAVE"
    ANALYSE = "ANALYSE"
    COMMENT_DRAFT = "COMMENT_DRAFT"
    SKIP = "SKIP"


class VideoStatus(str, enum.Enum):
    DISCOVERED = "discovered"
    SELECTED = "selected"
    ANALYSED = "analysed"
    SKIPPED = "skipped"
    ERROR = "error"


class DraftStatus(str, enum.Enum):
    PENDING = "pending"
    APPROVED = "approved"  # approved by a human, to post by hand
    REJECTED = "rejected"
    POSTED = "posted"  # a human clicked "Approve & post"; posted via the official API


class SessionStatus(str, enum.Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"


class DeviceStatus(str, enum.Enum):
    UNKNOWN = "unknown"
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    NOT_CONFIGURED = "not_configured"
    ERROR = "error"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    campaigns: Mapped[list[Campaign]] = relationship(back_populates="user")


class DeviceConnection(Base):
    __tablename__ = "device_connections"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    provider: Mapped[str] = mapped_column(String(50), default="devicefarm.io")
    name: Mapped[str] = mapped_column(String(200))
    adb_address: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[DeviceStatus] = mapped_column(_enum(DeviceStatus, "device_status"), default=DeviceStatus.UNKNOWN)
    model: Mapped[str | None] = mapped_column(String(200))
    android_version: Mapped[str | None] = mapped_column(String(50))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Campaign(Base):
    __tablename__ = "research_campaigns"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(200))
    niche: Mapped[str] = mapped_column(String(500))
    keywords: Mapped[list[str]] = mapped_column(JSON, default=list)
    status: Mapped[CampaignStatus] = mapped_column(
        _enum(CampaignStatus, "campaign_status"), default=CampaignStatus.IDLE
    )
    agent_state: Mapped[AgentState] = mapped_column(_enum(AgentState, "agent_state"), default=AgentState.INACTIVE)
    agent_state_detail: Mapped[str | None] = mapped_column(Text)
    # Profile built by Claude from the samples: subtopics, keywords, audience ...
    niche_profile: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    search_queries: Mapped[list[str]] = mapped_column(JSON, default=list)
    next_query_index: Mapped[int] = mapped_column(Integer, default=0)
    active_sample_id: Mapped[int | None] = mapped_column(
        ForeignKey("sample_videos.id", ondelete="SET NULL", use_alter=True, name="fk_campaign_active_sample")
    )
    last_session_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    user: Mapped[User] = relationship(back_populates="campaigns")
    settings: Mapped[AgentSettings] = relationship(
        back_populates="campaign", uselist=False, cascade="all, delete-orphan"
    )
    samples: Mapped[list[SampleVideo]] = relationship(
        back_populates="campaign", foreign_keys="SampleVideo.campaign_id", cascade="all, delete-orphan"
    )


class AgentSettings(Base):
    __tablename__ = "agent_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("research_campaigns.id", ondelete="CASCADE"), unique=True
    )
    timezone: Mapped[str] = mapped_column(String(64), default="Africa/Lagos")
    # Operating window, local time in `timezone`. start == end means all day.
    operating_start_hour: Mapped[int] = mapped_column(Integer, default=8)
    operating_end_hour: Mapped[int] = mapped_column(Integer, default=22)
    # 0 = Monday ... 6 = Sunday
    operating_days: Mapped[list[int]] = mapped_column(JSON, default=lambda: [0, 1, 2, 3, 4, 5, 6])
    session_interval_minutes: Mapped[int] = mapped_column(Integer, default=60)
    # Daily research limits (reset at local midnight)
    daily_session_limit: Mapped[int] = mapped_column(Integer, default=12)
    daily_discovery_limit: Mapped[int] = mapped_column(Integer, default=150)
    daily_analysis_limit: Mapped[int] = mapped_column(Integer, default=40)
    daily_watch_limit: Mapped[int] = mapped_column(Integer, default=15)
    daily_youtube_quota_units: Mapped[int] = mapped_column(Integer, default=3000)
    # Per-session tuning
    queries_per_session: Mapped[int] = mapped_column(Integer, default=2)
    results_per_query: Mapped[int] = mapped_column(Integer, default=15)
    analyses_per_session: Mapped[int] = mapped_column(Integer, default=6)
    min_relevance_to_analyse: Mapped[int] = mapped_column(Integer, default=55)
    # Device playback
    watch_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    watch_seconds_per_video: Mapped[int] = mapped_column(Integer, default=90)
    frames_per_video: Mapped[int] = mapped_column(Integer, default=4)
    max_video_minutes_to_watch: Mapped[int] = mapped_column(Integer, default=60)
    # Guarded tap/swipe navigation: skip ads, dismiss pop-ups
    device_navigation_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # Open description -> "Show transcript" on the phone and read it
    device_read_transcript: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # Search each query in the YouTube app too and record where results rank there
    device_search_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Watch the whole video (up to max_video_minutes_to_watch) instead of a short window
    watch_full_video: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    comment_drafts_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Max comments a person can approve-and-post per local day for this campaign
    daily_comment_post_limit: Mapped[int] = mapped_column(Integer, default=5, server_default="5")
    # API title lookups for videos seen only in the app (each costs ~101 quota units)
    daily_app_lookup_limit: Mapped[int] = mapped_column(Integer, default=10, server_default="10")
    # Ads while watching: wait this many seconds after Skip appears, and let
    # ads 1..N of every 10 play to the end (fixed rotation, not random)
    ad_skip_after_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    ads_watched_in_full_per_10: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # When the YouTube quota budget is used up, keep researching on the phone
    # by following YouTube's suggestions under the videos (no quota needed)
    suggestions_when_quota_out: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    skip_shorts: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    english_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    nexlev_discovery: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    daily_nexlev_searches: Mapped[int] = mapped_column(Integer, default=20, server_default="20")
    # Follow YouTube's suggestions on the phone every session (not only when the
    # YouTube quota runs out), with whatever analyses and watch time are left.
    suggestions_every_session: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # NexLev "similar videos" lookups a day, for videos Claude saved (10 NexLev quota each).
    daily_nexlev_similar: Mapped[int] = mapped_column(Integer, default=5, server_default="5")
    # DeviceFarm phone for this campaign's runs; None = any free phone
    phone_id: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    campaign: Mapped[Campaign] = relationship(back_populates="settings")


class SampleVideo(Base):
    __tablename__ = "sample_videos"

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("research_campaigns.id", ondelete="CASCADE"), index=True)
    youtube_video_id: Mapped[str] = mapped_column(String(32))
    url: Mapped[str] = mapped_column(String(500))
    title: Mapped[str | None] = mapped_column(String(500))
    channel_title: Mapped[str | None] = mapped_column(String(300))
    description: Mapped[str | None] = mapped_column(Text)
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)
    duration_seconds: Mapped[int | None] = mapped_column(Integer)
    transcript_available: Mapped[bool] = mapped_column(Boolean, default=False)
    # pending | analysed | failed
    status: Mapped[str] = mapped_column(String(20), default="pending")
    analysis: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    analysed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    campaign: Mapped[Campaign] = relationship(back_populates="samples", foreign_keys=[campaign_id])


class DiscoveredVideo(Base):
    __tablename__ = "discovered_videos"
    __table_args__ = (
        UniqueConstraint("campaign_id", "youtube_video_id", name="uq_discovered_campaign_video"),
        Index("ix_discovered_campaign_status", "campaign_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("research_campaigns.id", ondelete="CASCADE"))
    session_id: Mapped[int | None] = mapped_column(ForeignKey("research_sessions.id", ondelete="SET NULL"))
    youtube_video_id: Mapped[str] = mapped_column(String(32))
    url: Mapped[str] = mapped_column(String(500))
    title: Mapped[str] = mapped_column(String(500))
    channel_id: Mapped[str | None] = mapped_column(String(64))
    channel_title: Mapped[str | None] = mapped_column(String(300))
    description: Mapped[str | None] = mapped_column(Text)
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)
    thumbnail_url: Mapped[str | None] = mapped_column(String(500))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_seconds: Mapped[int | None] = mapped_column(Integer)
    language: Mapped[str | None] = mapped_column(String(16))
    view_count: Mapped[int | None] = mapped_column(Integer)
    like_count: Mapped[int | None] = mapped_column(Integer)
    comment_count: Mapped[int | None] = mapped_column(Integer)
    search_query: Mapped[str | None] = mapped_column(String(500))
    # Position in the YouTube app's own search results for search_query (1 = top), if seen there
    app_search_rank: Mapped[int | None] = mapped_column(Integer)
    # "api" (YouTube Data API search) or "app" (seen in the app's results, then identified by title)
    discovered_via: Mapped[str] = mapped_column(String(10), default="api", server_default="api")
    relevance_score: Mapped[float | None] = mapped_column(Float)  # 0-100, from Claude triage
    triage_reason: Mapped[str | None] = mapped_column(Text)
    status: Mapped[VideoStatus] = mapped_column(_enum(VideoStatus, "video_status"), default=VideoStatus.DISCOVERED)
    decision: Mapped[Decision | None] = mapped_column(_enum(Decision, "decision"))
    error: Mapped[str | None] = mapped_column(Text)
    discovered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    analyses: Mapped[list[VideoAnalysis]] = relationship(back_populates="video", cascade="all, delete-orphan")


class VideoAnalysis(Base):
    __tablename__ = "video_analyses"

    id: Mapped[int] = mapped_column(primary_key=True)
    video_id: Mapped[int] = mapped_column(ForeignKey("discovered_videos.id", ondelete="CASCADE"), index=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("research_campaigns.id", ondelete="CASCADE"), index=True)
    session_id: Mapped[int | None] = mapped_column(ForeignKey("research_sessions.id", ondelete="SET NULL"))
    # "triage" (metadata-only quick skip) or "full" (metadata + optional playback frames)
    stage: Mapped[str] = mapped_column(String(20), default="full")
    decision: Mapped[Decision] = mapped_column(_enum(Decision, "decision"))
    relevance_score: Mapped[int | None] = mapped_column(Integer)  # 0-10
    quality_score: Mapped[int | None] = mapped_column(Integer)
    similarity_score: Mapped[int | None] = mapped_column(Integer)
    audience_interest_score: Mapped[int | None] = mapped_column(Integer)
    novelty_score: Mapped[int | None] = mapped_column(Integer)
    offers_something_new: Mapped[bool | None] = mapped_column(Boolean)
    deserves_further_analysis: Mapped[bool | None] = mapped_column(Boolean)
    explanation: Mapped[str] = mapped_column(Text)
    summary: Mapped[str | None] = mapped_column(Text)
    key_topics: Mapped[list[str]] = mapped_column(JSON, default=list)
    discussion_points: Mapped[list[str]] = mapped_column(JSON, default=list)
    insights: Mapped[list[str]] = mapped_column(JSON, default=list)
    watched_on_device: Mapped[bool] = mapped_column(Boolean, default=False)
    watch_seconds: Mapped[int] = mapped_column(Integer, default=0)
    frames_analysed: Mapped[int] = mapped_column(Integer, default=0)
    watch_notes: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)

    video: Mapped[DiscoveredVideo] = relationship(back_populates="analyses")


class CommentDraft(Base):
    __tablename__ = "comment_drafts"

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("research_campaigns.id", ondelete="CASCADE"), index=True)
    video_id: Mapped[int] = mapped_column(ForeignKey("discovered_videos.id", ondelete="CASCADE"))
    analysis_id: Mapped[int | None] = mapped_column(ForeignKey("video_analyses.id", ondelete="SET NULL"))
    text: Mapped[str] = mapped_column(Text)
    rationale: Mapped[str | None] = mapped_column(Text)
    status: Mapped[DraftStatus] = mapped_column(_enum(DraftStatus, "draft_status"), default=DraftStatus.PENDING)
    reviewer_note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set only by the human "Approve & post" action
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    posted_comment_id: Mapped[str | None] = mapped_column(String(100))
    posted_channel_title: Mapped[str | None] = mapped_column(String(300))
    post_error: Mapped[str | None] = mapped_column(Text)

    video: Mapped[DiscoveredVideo] = relationship()


class YouTubeAccount(Base):
    """The user's own YouTube channel, connected with OAuth for posting
    comments they approve. The refresh token is encrypted at rest."""

    __tablename__ = "youtube_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True)
    channel_id: Mapped[str] = mapped_column(String(64))
    channel_title: Mapped[str] = mapped_column(String(300))
    refresh_token_encrypted: Mapped[str] = mapped_column(Text)
    scope: Mapped[str] = mapped_column(Text)
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_error: Mapped[str | None] = mapped_column(Text)


class NexLevConnection(Base):
    """The user's NexLev account, signed in through NexLev's MCP OAuth, so the
    worker uses NexLev MCP under the account's MCP limits instead of the
    API key's monthly quota. One row. Tokens are encrypted at rest."""

    __tablename__ = "nexlev_connections"

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[str] = mapped_column(String(300))
    redirect_uri: Mapped[str] = mapped_column(Text)
    access_token_encrypted: Mapped[str | None] = mapped_column(Text)
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    scope: Mapped[str | None] = mapped_column(Text)
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)


class ResearchSession(Base):
    __tablename__ = "research_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("research_campaigns.id", ondelete="CASCADE"), index=True)
    trigger: Mapped[str] = mapped_column(String(20), default="schedule")  # schedule | manual
    status: Mapped[SessionStatus] = mapped_column(_enum(SessionStatus, "session_status"), default=SessionStatus.RUNNING)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    queries_used: Mapped[list[str]] = mapped_column(JSON, default=list)
    videos_discovered: Mapped[int] = mapped_column(Integer, default=0)
    videos_analysed: Mapped[int] = mapped_column(Integer, default=0)
    videos_watched: Mapped[int] = mapped_column(Integer, default=0)
    videos_saved: Mapped[int] = mapped_column(Integer, default=0)
    videos_skipped: Mapped[int] = mapped_column(Integer, default=0)
    drafts_created: Mapped[int] = mapped_column(Integer, default=0)
    youtube_quota_units: Mapped[int] = mapped_column(Integer, default=0)
    claude_input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    claude_output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    summary: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)


class ActivityLog(Base):
    __tablename__ = "activity_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int | None] = mapped_column(
        ForeignKey("research_campaigns.id", ondelete="CASCADE"), index=True
    )
    session_id: Mapped[int | None] = mapped_column(ForeignKey("research_sessions.id", ondelete="SET NULL"))
    level: Mapped[str] = mapped_column(String(10), default="info")  # info | warning | error
    event: Mapped[str] = mapped_column(String(64))
    message: Mapped[str] = mapped_column(Text)
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
