from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class CampaignCreate(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    niche: str = Field(min_length=2, max_length=500)
    keywords: list[str] = Field(default_factory=list)
    sample_url: str = Field(min_length=5, max_length=500)
    # Settings to start with (phone included); omitted fields keep the defaults
    settings: "SettingsIn | None" = None

    @field_validator("keywords")
    @classmethod
    def _clean(cls, v: list[str]) -> list[str]:
        return [k.strip() for k in v if k and k.strip()][:30]


class CampaignUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    niche: str | None = Field(default=None, min_length=2, max_length=500)
    keywords: list[str] | None = None


class SampleCreate(BaseModel):
    url: str = Field(min_length=5, max_length=500)


class SampleOut(ORM):
    id: int
    youtube_video_id: str
    url: str
    title: str | None
    channel_title: str | None
    status: str
    analysis: dict[str, Any]
    error: str | None
    transcript_available: bool
    created_at: datetime
    analysed_at: datetime | None


class SettingsIn(BaseModel):
    timezone: str | None = None
    operating_start_hour: int | None = Field(default=None, ge=0, le=23)
    operating_end_hour: int | None = Field(default=None, ge=0, le=23)
    operating_days: list[int] | None = None
    session_interval_minutes: int | None = Field(default=None, ge=5, le=24 * 60)
    daily_session_limit: int | None = Field(default=None, ge=0, le=200)
    daily_discovery_limit: int | None = Field(default=None, ge=0, le=5000)
    daily_analysis_limit: int | None = Field(default=None, ge=0, le=1000)
    daily_watch_limit: int | None = Field(default=None, ge=0, le=500)
    daily_youtube_quota_units: int | None = Field(default=None, ge=0, le=1_000_000)
    queries_per_session: int | None = Field(default=None, ge=1, le=10)
    results_per_query: int | None = Field(default=None, ge=1, le=50)
    analyses_per_session: int | None = Field(default=None, ge=1, le=50)
    min_relevance_to_analyse: int | None = Field(default=None, ge=0, le=100)
    watch_enabled: bool | None = None
    watch_seconds_per_video: int | None = Field(default=None, ge=10, le=600)
    frames_per_video: int | None = Field(default=None, ge=1, le=10)
    max_video_minutes_to_watch: int | None = Field(default=None, ge=1, le=600)
    device_navigation_enabled: bool | None = None
    device_read_transcript: bool | None = None
    device_search_enabled: bool | None = None
    watch_full_video: bool | None = None
    comment_drafts_enabled: bool | None = None
    daily_comment_post_limit: int | None = Field(default=None, ge=0, le=50)
    daily_app_lookup_limit: int | None = Field(default=None, ge=0, le=50)
    ad_skip_after_seconds: int | None = Field(default=None, ge=0, le=60)
    ads_watched_in_full_per_10: int | None = Field(default=None, ge=0, le=10)
    suggestions_when_quota_out: bool | None = None
    skip_shorts: bool | None = None
    english_only: bool | None = None
    nexlev_discovery: bool | None = None
    daily_nexlev_searches: int | None = Field(default=None, ge=0, le=200)
    suggestions_every_session: bool | None = None
    daily_nexlev_similar: int | None = Field(default=None, ge=0, le=50)
    # "" = any free phone
    phone_id: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9-]*$")

    @field_validator("operating_days")
    @classmethod
    def _days(cls, v: list[int] | None) -> list[int] | None:
        if v is None:
            return v
        if any(d < 0 or d > 6 for d in v):
            raise ValueError("operating_days must contain 0 (Mon) .. 6 (Sun)")
        return sorted(set(v))

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str | None) -> str | None:
        if v is None:
            return v
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {v!r}") from exc
        return v


class SettingsOut(ORM):
    timezone: str
    operating_start_hour: int
    operating_end_hour: int
    operating_days: list[int]
    session_interval_minutes: int
    daily_session_limit: int
    daily_discovery_limit: int
    daily_analysis_limit: int
    daily_watch_limit: int
    daily_youtube_quota_units: int
    queries_per_session: int
    results_per_query: int
    analyses_per_session: int
    min_relevance_to_analyse: int
    watch_enabled: bool
    watch_seconds_per_video: int
    frames_per_video: int
    max_video_minutes_to_watch: int
    device_navigation_enabled: bool
    device_read_transcript: bool
    device_search_enabled: bool
    watch_full_video: bool
    comment_drafts_enabled: bool
    daily_comment_post_limit: int
    daily_app_lookup_limit: int
    ad_skip_after_seconds: int
    ads_watched_in_full_per_10: int
    phone_id: str | None = None
    suggestions_when_quota_out: bool = False
    skip_shorts: bool = False
    english_only: bool = False
    nexlev_discovery: bool = False
    daily_nexlev_searches: int = 20
    suggestions_every_session: bool = False
    daily_nexlev_similar: int = 5


class CampaignOut(ORM):
    id: int
    name: str
    niche: str
    keywords: list[str]
    status: str
    agent_state: str
    agent_state_detail: str | None
    niche_profile: dict[str, Any]
    search_queries: list[str]
    active_sample_id: int | None
    last_session_finished_at: datetime | None
    created_at: datetime


class AnalysisOut(ORM):
    id: int
    stage: str
    decision: str
    relevance_score: int | None
    quality_score: int | None
    similarity_score: int | None
    audience_interest_score: int | None
    novelty_score: int | None
    offers_something_new: bool | None
    deserves_further_analysis: bool | None
    explanation: str
    summary: str | None
    key_topics: list[str]
    discussion_points: list[str]
    insights: list[str]
    watched_on_device: bool
    watch_seconds: int
    frames_analysed: int
    watch_notes: str | None
    model: str | None
    created_at: datetime


class VideoOut(ORM):
    id: int
    youtube_video_id: str
    url: str
    title: str
    channel_title: str | None
    thumbnail_url: str | None
    published_at: datetime | None
    duration_seconds: int | None
    view_count: int | None
    like_count: int | None
    comment_count: int | None
    search_query: str | None
    app_search_rank: int | None = None
    discovered_via: str = "api"
    relevance_score: float | None
    triage_reason: str | None
    status: str
    decision: str | None
    error: str | None
    discovered_at: datetime
    processed_at: datetime | None
    latest_analysis: AnalysisOut | None = None


class DraftOut(ORM):
    id: int
    video_id: int
    text: str
    rationale: str | None
    status: str
    reviewer_note: str | None
    created_at: datetime
    reviewed_at: datetime | None
    posted_at: datetime | None = None
    posted_comment_id: str | None = None
    posted_channel_title: str | None = None
    post_error: str | None = None
    video_title: str | None = None
    video_url: str | None = None
    comment_url: str | None = None


class YouTubeAccountOut(BaseModel):
    configured: bool
    connected: bool
    channel_id: str | None = None
    channel_title: str | None = None
    connected_at: datetime | None = None
    last_error: str | None = None
    redirect_uri: str


class DraftReview(BaseModel):
    text: str | None = Field(default=None, max_length=10_000)
    note: str | None = Field(default=None, max_length=2_000)


class SessionOut(ORM):
    id: int
    trigger: str
    status: str
    started_at: datetime
    finished_at: datetime | None
    queries_used: list[str]
    videos_discovered: int
    videos_analysed: int
    videos_watched: int
    videos_saved: int
    videos_skipped: int
    drafts_created: int
    youtube_quota_units: int
    claude_input_tokens: int
    claude_output_tokens: int
    summary: str | None
    error: str | None


class ActivityOut(ORM):
    id: int
    session_id: int | None
    level: str
    event: str
    message: str
    data: dict[str, Any]
    created_at: datetime


class DeviceOut(ORM):
    id: int
    provider: str
    name: str
    adb_address: str | None
    status: str
    model: str | None
    android_version: str | None
    last_seen_at: datetime | None
    last_checked_at: datetime | None
    last_error: str | None


CampaignCreate.model_rebuild()
