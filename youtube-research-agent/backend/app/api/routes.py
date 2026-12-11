from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agent import activity
from app.agent.schedule import _tz, daily_usage, local_day_bounds
from app.api.deps import Dispatcher, get_dispatcher
from app.bootstrap import ensure_defaults
from app.config import get_settings
from app.db import get_db
from app.models import (
    ActivityLog,
    AgentSettings,
    AgentState,
    Campaign,
    CampaignStatus,
    CommentDraft,
    Decision,
    DeviceConnection,
    DiscoveredVideo,
    DraftStatus,
    ResearchSession,
    SampleVideo,
    VideoAnalysis,
    VideoStatus,
    utcnow,
)
from app.schemas import (
    ActivityOut,
    AnalysisOut,
    CampaignCreate,
    CampaignOut,
    CampaignUpdate,
    DeviceOut,
    DraftOut,
    DraftReview,
    SampleCreate,
    SampleOut,
    SessionOut,
    SettingsIn,
    SettingsOut,
    VideoOut,
)
from app.services.youtube import extract_video_id, watch_url

router = APIRouter(prefix="/api")


def _campaign(db: Session, campaign_id: int) -> Campaign:
    c = db.get(Campaign, campaign_id)
    if c is None:
        raise HTTPException(404, "Campaign not found")
    return c


def _video_id_or_422(url: str) -> str:
    try:
        return extract_video_id(url)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


# --------------------------------------------------------------------------
# Status
# --------------------------------------------------------------------------
@router.get("/status")
def status(db: Session = Depends(get_db)) -> dict:
    s = get_settings()
    device = db.scalars(select(DeviceConnection).order_by(DeviceConnection.id)).first()
    return {
        "integrations": {
            "claude_configured": bool(s.anthropic_api_key),
            "claude_model": s.claude_model,
            "youtube_configured": bool(s.youtube_api_key),
            "device_configured": bool(s.device_adb_address),
            "transcript_provider": s.transcript_provider,
        },
        "device": DeviceOut.model_validate(device).model_dump() if device else None,
        "safety": {
            "auto_engagement": False,
            "note": "The agent never posts comments, likes, subscribes or otherwise engages. "
            "Comment drafts require human review; a comment is posted only when a person clicks Approve & post.",
        },
    }


# --------------------------------------------------------------------------
# Campaigns
# --------------------------------------------------------------------------
@router.get("/campaigns", response_model=list[CampaignOut])
def list_campaigns(db: Session = Depends(get_db)) -> list[Campaign]:
    return list(db.scalars(select(Campaign).order_by(Campaign.created_at.desc())))


@router.post("/campaigns", response_model=CampaignOut, status_code=201)
def create_campaign(
    body: CampaignCreate, db: Session = Depends(get_db), dispatcher: Dispatcher = Depends(get_dispatcher)
) -> Campaign:
    vid = _video_id_or_422(body.sample_url)
    user = ensure_defaults(db)
    campaign = Campaign(
        user_id=user.id,
        name=body.name or body.niche[:200],
        niche=body.niche.strip(),
        keywords=body.keywords,
        agent_state=AgentState.INACTIVE,
    )
    campaign.settings = AgentSettings()
    if body.settings is not None:
        _apply_settings(campaign.settings, body.settings)
    db.add(campaign)
    db.flush()
    sample = SampleVideo(campaign_id=campaign.id, youtube_video_id=vid, url=watch_url(vid))
    db.add(sample)
    db.flush()
    campaign.active_sample_id = sample.id
    activity.record(db, "campaign_created", f"Campaign created for niche '{campaign.niche}'", campaign_id=campaign.id)
    db.commit()
    dispatcher.analyse_sample(sample.id)
    return campaign


@router.get("/campaigns/{campaign_id}")
def get_campaign(campaign_id: int, db: Session = Depends(get_db)) -> dict:
    c = _campaign(db, campaign_id)
    now = utcnow()
    totals = dict(
        db.execute(
            select(DiscoveredVideo.status, func.count(DiscoveredVideo.id))
            .where(DiscoveredVideo.campaign_id == campaign_id)
            .group_by(DiscoveredVideo.status)
        ).all()
    )
    decisions = dict(
        db.execute(
            select(DiscoveredVideo.decision, func.count(DiscoveredVideo.id))
            .where(DiscoveredVideo.campaign_id == campaign_id, DiscoveredVideo.decision.is_not(None))
            .group_by(DiscoveredVideo.decision)
        ).all()
    )
    pending_drafts = db.scalar(
        select(func.count(CommentDraft.id)).where(
            CommentDraft.campaign_id == campaign_id, CommentDraft.status == DraftStatus.PENDING
        )
    )
    active_sample = db.get(SampleVideo, c.active_sample_id) if c.active_sample_id else None
    usage = daily_usage(db, campaign_id, c.settings, now)
    return {
        "campaign": CampaignOut.model_validate(c).model_dump(),
        "settings": SettingsOut.model_validate(c.settings).model_dump(),
        "active_sample": SampleOut.model_validate(active_sample).model_dump() if active_sample else None,
        "stats": {
            "discovered": sum(totals.values()),
            "awaiting_triage": totals.get(VideoStatus.DISCOVERED, 0),
            "selected_for_analysis": totals.get(VideoStatus.SELECTED, 0),
            "analysed": db.scalar(
                select(func.count(func.distinct(VideoAnalysis.video_id))).where(
                    VideoAnalysis.campaign_id == campaign_id, VideoAnalysis.stage == "full"
                )
            ),
            "saved": decisions.get(Decision.SAVE, 0),
            "analyse": decisions.get(Decision.ANALYSE, 0),
            "comment_draft": decisions.get(Decision.COMMENT_DRAFT, 0),
            "skipped": decisions.get(Decision.SKIP, 0),
            "errors": totals.get(VideoStatus.ERROR, 0),
            "drafts_pending": pending_drafts,
        },
        "today": {
            **usage.as_dict(),
            "limits": {
                "sessions": c.settings.daily_session_limit,
                "discovered": c.settings.daily_discovery_limit,
                "analysed": c.settings.daily_analysis_limit,
                "watched": c.settings.daily_watch_limit,
                "youtube_units": c.settings.daily_youtube_quota_units,
            },
        },
    }


@router.patch("/campaigns/{campaign_id}", response_model=CampaignOut)
def update_campaign(
    campaign_id: int,
    body: CampaignUpdate,
    db: Session = Depends(get_db),
    dispatcher: Dispatcher = Depends(get_dispatcher),
) -> Campaign:
    """Change niche / keywords. A niche change re-analyses the active sample so
    search queries are regenerated for the new niche."""
    c = _campaign(db, campaign_id)
    niche_changed = False
    if body.name is not None:
        c.name = body.name
    if body.niche is not None and body.niche.strip() != c.niche:
        c.niche = body.niche.strip()
        niche_changed = True
    if body.keywords is not None:
        cleaned = [k.strip() for k in body.keywords if k.strip()][:30]
        niche_changed = niche_changed or cleaned != c.keywords
        c.keywords = cleaned
    sample_to_analyse = None
    if niche_changed:
        c.search_queries = []
        c.niche_profile = {}
        c.next_query_index = 0
        if c.active_sample_id:
            sample = db.get(SampleVideo, c.active_sample_id)
            if sample:
                sample.status = "pending"
                sample_to_analyse = sample.id
        activity.record(db, "niche_changed", f"Niche changed to '{c.niche}' (keywords: {c.keywords})",
                        campaign_id=c.id)
    db.commit()
    if sample_to_analyse:
        dispatcher.analyse_sample(sample_to_analyse)
    return c


@router.get("/campaigns/{campaign_id}/samples", response_model=list[SampleOut])
def list_samples(campaign_id: int, db: Session = Depends(get_db)) -> list[SampleVideo]:
    _campaign(db, campaign_id)
    return list(
        db.scalars(select(SampleVideo).where(SampleVideo.campaign_id == campaign_id).order_by(SampleVideo.id.desc()))
    )


@router.post("/campaigns/{campaign_id}/samples", response_model=SampleOut, status_code=201)
def add_sample(
    campaign_id: int,
    body: SampleCreate,
    db: Session = Depends(get_db),
    dispatcher: Dispatcher = Depends(get_dispatcher),
) -> SampleVideo:
    c = _campaign(db, campaign_id)
    vid = _video_id_or_422(body.url)
    sample = SampleVideo(campaign_id=c.id, youtube_video_id=vid, url=watch_url(vid))
    db.add(sample)
    db.flush()
    c.active_sample_id = sample.id
    activity.record(db, "sample_submitted", f"New sample video submitted: {sample.url}", campaign_id=c.id)
    db.commit()
    dispatcher.analyse_sample(sample.id)
    return sample


# --------------------------------------------------------------------------
# Agent control
# --------------------------------------------------------------------------
def _transition(db: Session, c: Campaign, allowed: set[CampaignStatus], target: CampaignStatus, label: str) -> None:
    if c.status not in allowed:
        raise HTTPException(409, f"Cannot {label} an agent that is {c.status.value}")
    c.status = target
    if target == CampaignStatus.RUNNING:
        c.agent_state = AgentState.WAITING
        c.agent_state_detail = "Starting…"
    else:
        c.agent_state = AgentState.INACTIVE
        c.agent_state_detail = f"Agent {target.value} by user"
    activity.record(db, f"agent_{label}", f"Agent {label} requested", campaign_id=c.id)
    db.commit()


@router.post("/campaigns/{campaign_id}/start", response_model=CampaignOut)
def start(campaign_id: int, db: Session = Depends(get_db), dispatcher: Dispatcher = Depends(get_dispatcher)):
    c = _campaign(db, campaign_id)
    # Only one campaign uses the single device at a time.
    for other in db.scalars(select(Campaign).where(Campaign.status == CampaignStatus.RUNNING, Campaign.id != c.id)):
        other.status = CampaignStatus.PAUSED
        other.agent_state = AgentState.INACTIVE
        other.agent_state_detail = f"Paused because campaign #{c.id} was started"
        activity.record(db, "agent_pause", other.agent_state_detail, campaign_id=other.id)
    _transition(db, c, {CampaignStatus.IDLE, CampaignStatus.STOPPED}, CampaignStatus.RUNNING, "start")
    dispatcher.run_session(c.id, "manual")
    return c


@router.post("/campaigns/{campaign_id}/pause", response_model=CampaignOut)
def pause(campaign_id: int, db: Session = Depends(get_db)):
    c = _campaign(db, campaign_id)
    _transition(db, c, {CampaignStatus.RUNNING}, CampaignStatus.PAUSED, "pause")
    return c


@router.post("/campaigns/{campaign_id}/resume", response_model=CampaignOut)
def resume(campaign_id: int, db: Session = Depends(get_db)):
    c = _campaign(db, campaign_id)
    other = db.scalars(
        select(Campaign).where(Campaign.status == CampaignStatus.RUNNING, Campaign.id != c.id)
    ).first()
    if other is not None:
        raise HTTPException(409, f"Campaign #{other.id} is already running on the device; pause it first")
    _transition(db, c, {CampaignStatus.PAUSED}, CampaignStatus.RUNNING, "resume")
    return c


@router.post("/campaigns/{campaign_id}/stop", response_model=CampaignOut)
def stop(campaign_id: int, db: Session = Depends(get_db)):
    c = _campaign(db, campaign_id)
    _transition(db, c, {CampaignStatus.RUNNING, CampaignStatus.PAUSED}, CampaignStatus.STOPPED, "stop")
    return c


@router.post("/campaigns/{campaign_id}/run-now", status_code=202)
def run_now(campaign_id: int, db: Session = Depends(get_db), dispatcher: Dispatcher = Depends(get_dispatcher)):
    c = _campaign(db, campaign_id)
    if c.status != CampaignStatus.RUNNING:
        raise HTTPException(409, "Start or resume the agent first")
    from app.services import progress

    progress.set_state(c.id, "queued", "Waiting for the worker to pick up the run")
    dispatcher.run_session(c.id, "manual")
    return {"queued": True}


@router.get("/campaigns/{campaign_id}/progress")
def run_progress(campaign_id: int, db: Session = Depends(get_db)) -> dict | None:
    from app.services import progress

    _campaign(db, campaign_id)
    return progress.get(campaign_id)


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------
def _apply_settings(target: AgentSettings, body: SettingsIn) -> dict:
    changes = body.model_dump(exclude_none=True)
    for key, value in changes.items():
        setattr(target, key, value or None if key == "phone_id" else value)
    return changes


@router.get("/settings/defaults")
def settings_defaults() -> dict:
    """The settings a new campaign starts with, for the create form."""
    out = {}
    for name in SettingsIn.model_fields:
        col = AgentSettings.__table__.columns.get(name)
        default = col.default.arg if col is not None and col.default is not None else None
        out[name] = default(None) if callable(default) else default
    return out


@router.get("/campaigns/{campaign_id}/settings", response_model=SettingsOut)
def get_agent_settings(campaign_id: int, db: Session = Depends(get_db)):
    return _campaign(db, campaign_id).settings


@router.put("/campaigns/{campaign_id}/settings", response_model=SettingsOut)
def update_agent_settings(campaign_id: int, body: SettingsIn, db: Session = Depends(get_db)):
    c = _campaign(db, campaign_id)
    changes = _apply_settings(c.settings, body)
    activity.record(db, "settings_changed", f"Settings updated: {', '.join(changes) or 'no changes'}",
                    campaign_id=c.id, data=changes)
    db.commit()
    return c.settings


# --------------------------------------------------------------------------
# Videos, analyses
# --------------------------------------------------------------------------
def _video_out(v: DiscoveredVideo, latest: VideoAnalysis | None) -> VideoOut:
    out = VideoOut.model_validate(v)
    out.latest_analysis = AnalysisOut.model_validate(latest) if latest else None
    return out


@router.get("/campaigns/{campaign_id}/videos", response_model=list[VideoOut])
def list_videos(
    campaign_id: int,
    status_: VideoStatus | None = Query(default=None, alias="status"),
    decision: Decision | None = None,
    limit: int = Query(default=50, le=200),
    offset: int = 0,
    db: Session = Depends(get_db),
):
    _campaign(db, campaign_id)
    q = select(DiscoveredVideo).where(DiscoveredVideo.campaign_id == campaign_id)
    if status_:
        q = q.where(DiscoveredVideo.status == status_)
    if decision:
        q = q.where(DiscoveredVideo.decision == decision)
    q = q.order_by(func.coalesce(DiscoveredVideo.processed_at, DiscoveredVideo.discovered_at).desc())
    videos = list(db.scalars(q.limit(limit).offset(offset)))
    latest: dict[int, VideoAnalysis] = {}
    if videos:
        for a in db.scalars(
            select(VideoAnalysis)
            .where(VideoAnalysis.video_id.in_([v.id for v in videos]))
            .order_by(VideoAnalysis.created_at.asc())
        ):
            latest[a.video_id] = a
    return [_video_out(v, latest.get(v.id)) for v in videos]


@router.get("/videos/{video_id}")
def get_video(video_id: int, db: Session = Depends(get_db)) -> dict:
    v = db.get(DiscoveredVideo, video_id)
    if v is None:
        raise HTTPException(404, "Video not found")
    analyses = sorted(v.analyses, key=lambda a: a.created_at)
    return {
        "video": _video_out(v, analyses[-1] if analyses else None).model_dump(),
        "analyses": [AnalysisOut.model_validate(a).model_dump() for a in analyses],
    }


# --------------------------------------------------------------------------
# Comment drafts (human review; posting only via the human "Approve & post" action)
# --------------------------------------------------------------------------
def _draft_out(d: CommentDraft) -> DraftOut:
    out = DraftOut.model_validate(d)
    out.video_title = d.video.title if d.video else None
    out.video_url = d.video.url if d.video else None
    if d.posted_comment_id and d.video:
        out.comment_url = f"{d.video.url}&lc={d.posted_comment_id}"
    return out


@router.get("/campaigns/{campaign_id}/drafts", response_model=list[DraftOut])
def list_drafts(
    campaign_id: int,
    status_: DraftStatus | None = Query(default=DraftStatus.PENDING, alias="status"),
    db: Session = Depends(get_db),
):
    _campaign(db, campaign_id)
    q = select(CommentDraft).where(CommentDraft.campaign_id == campaign_id)
    if status_:
        q = q.where(CommentDraft.status == status_)
    return [_draft_out(d) for d in db.scalars(q.order_by(CommentDraft.created_at.desc()).limit(200))]


def _review(db: Session, draft_id: int, body: DraftReview, target: DraftStatus | None) -> DraftOut:
    d = db.get(CommentDraft, draft_id)
    if d is None:
        raise HTTPException(404, "Draft not found")
    if body.text is not None:
        if not body.text.strip():
            raise HTTPException(422, "Draft text cannot be empty")
        d.text = body.text.strip()
    if body.note is not None:
        d.reviewer_note = body.note
    if target is not None:
        d.status = target
        d.reviewed_at = utcnow()
        activity.record(db, f"draft_{target.value}", f"Comment draft #{d.id} {target.value} by reviewer",
                        campaign_id=d.campaign_id)
    db.commit()
    return _draft_out(d)


@router.patch("/drafts/{draft_id}", response_model=DraftOut)
def edit_draft(draft_id: int, body: DraftReview, db: Session = Depends(get_db)):
    return _review(db, draft_id, body, None)


@router.post("/drafts/{draft_id}/approve", response_model=DraftOut)
def approve_draft(draft_id: int, body: DraftReview | None = None, db: Session = Depends(get_db)):
    """Marks the draft approved for the human to post by hand. Use /post to post it via the API."""
    return _review(db, draft_id, body or DraftReview(), DraftStatus.APPROVED)


@router.post("/drafts/{draft_id}/reject", response_model=DraftOut)
def reject_draft(draft_id: int, body: DraftReview | None = None, db: Session = Depends(get_db)):
    return _review(db, draft_id, body or DraftReview(), DraftStatus.REJECTED)


# --------------------------------------------------------------------------
# History, activity, reports
# --------------------------------------------------------------------------
@router.get("/campaigns/{campaign_id}/sessions", response_model=list[SessionOut])
def list_sessions(campaign_id: int, limit: int = Query(default=50, le=500), db: Session = Depends(get_db)):
    _campaign(db, campaign_id)
    return list(
        db.scalars(
            select(ResearchSession)
            .where(ResearchSession.campaign_id == campaign_id)
            .order_by(ResearchSession.started_at.desc())
            .limit(limit)
        )
    )


@router.get("/campaigns/{campaign_id}/activity", response_model=list[ActivityOut])
def list_activity(
    campaign_id: int,
    limit: int = Query(default=100, le=1000),
    level: str | None = None,
    db: Session = Depends(get_db),
):
    _campaign(db, campaign_id)
    q = select(ActivityLog).where(ActivityLog.campaign_id == campaign_id)
    if level:
        q = q.where(ActivityLog.level == level)
    return list(db.scalars(q.order_by(ActivityLog.created_at.desc(), ActivityLog.id.desc()).limit(limit)))


@router.get("/campaigns/{campaign_id}/reports/daily")
def daily_reports(campaign_id: int, days: int = Query(default=14, ge=1, le=90), db: Session = Depends(get_db)) -> list:
    c = _campaign(db, campaign_id)
    now = utcnow()
    tz = _tz(c.settings.timezone)
    reports = []
    for offset in range(days):
        day_now = now - timedelta(days=offset)
        start, end = local_day_bounds(c.settings, day_now)
        sess = db.execute(
            select(
                func.count(ResearchSession.id),
                func.coalesce(func.sum(ResearchSession.videos_discovered), 0),
                func.coalesce(func.sum(ResearchSession.youtube_quota_units), 0),
                func.coalesce(func.sum(ResearchSession.claude_input_tokens), 0),
                func.coalesce(func.sum(ResearchSession.claude_output_tokens), 0),
                func.count(ResearchSession.id).filter(ResearchSession.status == "failed"),
            ).where(
                ResearchSession.campaign_id == campaign_id,
                ResearchSession.started_at >= start,
                ResearchSession.started_at < end,
            )
        ).one()
        decisions = dict(
            db.execute(
                select(VideoAnalysis.decision, func.count(VideoAnalysis.id))
                .where(
                    VideoAnalysis.campaign_id == campaign_id,
                    VideoAnalysis.created_at >= start,
                    VideoAnalysis.created_at < end,
                )
                .group_by(VideoAnalysis.decision)
            ).all()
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
        drafts = db.scalar(
            select(func.count(CommentDraft.id)).where(
                CommentDraft.campaign_id == campaign_id,
                CommentDraft.created_at >= start,
                CommentDraft.created_at < end,
            )
        )
        top_saved = db.execute(
            select(DiscoveredVideo.id, DiscoveredVideo.title, DiscoveredVideo.url)
            .join(VideoAnalysis, VideoAnalysis.video_id == DiscoveredVideo.id)
            .where(
                VideoAnalysis.campaign_id == campaign_id,
                VideoAnalysis.decision == Decision.SAVE,
                VideoAnalysis.created_at >= start,
                VideoAnalysis.created_at < end,
            )
            .order_by(VideoAnalysis.relevance_score.desc().nulls_last())
            .limit(5)
        ).all()
        reports.append(
            {
                "date": start.astimezone(tz).date().isoformat(),
                "sessions": sess[0],
                "failed_sessions": sess[5],
                "discovered": sess[1],
                "analysed": analysed,
                "watched": watched,
                "saved": decisions.get(Decision.SAVE, 0),
                "analyse": decisions.get(Decision.ANALYSE, 0),
                "comment_drafts": drafts,
                "skipped": decisions.get(Decision.SKIP, 0),
                "youtube_quota_units": sess[2],
                "claude_input_tokens": sess[3],
                "claude_output_tokens": sess[4],
                "top_saved": [{"id": r[0], "title": r[1], "url": r[2]} for r in top_saved],
            }
        )
    return reports


# --------------------------------------------------------------------------
# Device
# --------------------------------------------------------------------------
@router.get("/device", response_model=DeviceOut | None)
def get_device(db: Session = Depends(get_db)):
    return db.scalars(select(DeviceConnection).order_by(DeviceConnection.id)).first()


@router.post("/device/check", response_model=DeviceOut | None)
def check_device(db: Session = Depends(get_db), dispatcher: Dispatcher = Depends(get_dispatcher)):
    dispatcher.check_device()
    db.expire_all()
    return db.scalars(select(DeviceConnection).order_by(DeviceConnection.id)).first()



@router.get("/phones")
def list_phones() -> dict:
    """DeviceFarm phones a campaign can be set to use. Read from DeviceFarm
    when this service has the API key, otherwise the worker's last list."""
    import redis

    from app import runtime
    from app.config import get_settings
    from app.services import phones

    s = get_settings()
    r = redis.Redis.from_url(s.redis_url)

    def fetch():
        if not s.devicefarm_api_key:
            raise RuntimeError("the worker has not saved the phone list yet; reload in a minute")
        return runtime.list_phones()

    found, error = phones.known_phones(r, fetch)
    busy = phones.busy_phone_ids(r)
    return {
        "phones": [{**p, "in_use_by_run": p["id"] in busy} for p in found],
        "default_phone_id": s.devicefarm_phone_id,
        "error": error if not found else None,
    }


# --------------------------------------------------------------------------
# Phone screen (latest screenshot the agent took)
# --------------------------------------------------------------------------
@router.get("/device/screen/info")
def device_screen_info() -> dict | None:
    from app.services import live_screen

    return live_screen.latest_meta()


@router.get("/device/screen")
def device_screen() -> Response:
    from app.services import live_screen

    jpeg = live_screen.latest_image()
    if not jpeg:
        return Response(status_code=204)
    return Response(content=jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
