"""Connect the user's YouTube channel and post comments a person approved.

Every post is a direct result of a person pressing "Approve & post" on one
draft in the dashboard. Nothing here is called by the research agent or the
scheduler, and there is no bulk or automatic posting.
"""

from __future__ import annotations

import html
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agent import activity
from app.agent.schedule import local_day_bounds
from app.bootstrap import ensure_defaults
from app.config import get_settings
from app.db import get_db
from app.models import Campaign, CommentDraft, DraftStatus, YouTubeAccount, utcnow
from app.schemas import DraftOut, DraftReview, YouTubeAccountOut
from app.services.crypto import SecretBox, SecretBoxError
from app.services.youtube_oauth import YouTubeAuthError, YouTubeOAuth, YouTubePostError

router = APIRouter(prefix="/api")

MIN_SECONDS_BETWEEN_POSTS = 60
MAX_COMMENT_CHARS = 2000


def get_oauth() -> YouTubeOAuth:
    s = get_settings()
    return YouTubeOAuth(
        s.google_oauth_client_id,
        s.google_oauth_client_secret,
        s.public_dashboard_url.rstrip("/") + "/api/youtube/oauth/callback",
        s.token_encryption_key,
    )


def _box() -> SecretBox:
    try:
        return SecretBox(get_settings().token_encryption_key)
    except SecretBoxError as exc:
        raise HTTPException(409, str(exc)) from exc


def _account(db: Session) -> YouTubeAccount | None:
    user = ensure_defaults(db)
    return db.scalars(select(YouTubeAccount).where(YouTubeAccount.user_id == user.id)).first()


@router.get("/youtube/account", response_model=YouTubeAccountOut)
def account_status(db: Session = Depends(get_db), oauth: YouTubeOAuth = Depends(get_oauth)):
    acct = _account(db)
    return YouTubeAccountOut(
        configured=oauth.configured,
        connected=acct is not None,
        channel_id=acct.channel_id if acct else None,
        channel_title=acct.channel_title if acct else None,
        connected_at=acct.connected_at if acct else None,
        last_error=acct.last_error if acct else None,
        redirect_uri=oauth.redirect_uri,
    )


@router.post("/youtube/connect")
def connect(oauth: YouTubeOAuth = Depends(get_oauth)) -> dict:
    try:
        return {"auth_url": oauth.auth_url(oauth.make_state())}
    except YouTubeAuthError as exc:
        raise HTTPException(409, str(exc)) from exc


def _page(title: str, message: str, ok: bool) -> HTMLResponse:
    colour = "#1a7f37" if ok else "#b42318"
    body = (
        f"<!doctype html><html><head><meta charset='utf-8'><title>{html.escape(title)}</title>"
        + ("<meta http-equiv='refresh' content='3;url=/'>" if ok else "")
        + "</head><body style='font-family:system-ui;max-width:36rem;margin:4rem auto;line-height:1.5'>"
        f"<h1 style='color:{colour}'>{html.escape(title)}</h1><p>{html.escape(message)}</p>"
        "<p><a href='/'>Back to the dashboard</a></p></body></html>"
    )
    return HTMLResponse(body, status_code=200 if ok else 400)


@router.get("/youtube/oauth/callback", response_class=HTMLResponse)
def oauth_callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    db: Session = Depends(get_db),
    oauth: YouTubeOAuth = Depends(get_oauth),
):
    if error:
        return _page("YouTube not connected", f"Google returned: {error}", ok=False)
    if not code or not state:
        return _page("YouTube not connected", "Missing code or state.", ok=False)
    try:
        oauth.check_state(state)
        box = SecretBox(get_settings().token_encryption_key)
        tokens = oauth.exchange_code(code)
        if not tokens.refresh_token:
            raise YouTubeAuthError("Google did not return a refresh token; remove the app's access in your "
                                   "Google account settings and connect again")
        channel = oauth.my_channel(tokens.access_token)
    except (YouTubeAuthError, SecretBoxError) as exc:
        return _page("YouTube not connected", str(exc), ok=False)
    user = ensure_defaults(db)
    acct = _account(db) or YouTubeAccount(user_id=user.id)
    acct.channel_id = channel.id
    acct.channel_title = channel.title
    acct.refresh_token_encrypted = box.encrypt(tokens.refresh_token)
    acct.scope = tokens.scope
    acct.connected_at = utcnow()
    acct.last_error = None
    db.add(acct)
    activity.record(db, "youtube_connected", f"YouTube channel '{channel.title}' connected for approved posting")
    db.commit()
    return _page("YouTube connected", f"Comments you approve will be posted as '{channel.title}'.", ok=True)


@router.delete("/youtube/account")
def disconnect(db: Session = Depends(get_db), oauth: YouTubeOAuth = Depends(get_oauth)) -> dict:
    acct = _account(db)
    if acct is None:
        return {"ok": True}
    try:
        oauth.revoke(SecretBox(get_settings().token_encryption_key).decrypt(acct.refresh_token_encrypted))
    except SecretBoxError:
        pass
    activity.record(db, "youtube_disconnected", f"YouTube channel '{acct.channel_title}' disconnected")
    db.delete(acct)
    db.commit()
    return {"ok": True}


@router.post("/drafts/{draft_id}/post", response_model=DraftOut)
def approve_and_post(
    draft_id: int,
    body: DraftReview | None = None,
    db: Session = Depends(get_db),
    oauth: YouTubeOAuth = Depends(get_oauth),
):
    """A person approved this one draft (optionally edited) and asked to post it."""
    from app.api.routes import _draft_out

    acct = _account(db)  # before the row lock: this may commit the default user
    d = db.scalars(select(CommentDraft).where(CommentDraft.id == draft_id).with_for_update()).first()
    if d is None:
        raise HTTPException(404, "Draft not found")
    if d.status == DraftStatus.POSTED:
        raise HTTPException(409, "This comment was already posted")
    if d.status == DraftStatus.REJECTED:
        raise HTTPException(409, "This draft was rejected; it cannot be posted")
    text = ((body.text if body and body.text is not None else d.text) or "").strip()
    if not text:
        raise HTTPException(422, "Comment text cannot be empty")
    if len(text) > MAX_COMMENT_CHARS:
        raise HTTPException(422, f"Comment is longer than {MAX_COMMENT_CHARS} characters")

    if acct is None:
        raise HTTPException(409, "Connect your YouTube channel first (Settings > YouTube channel)")
    if d.video.youtube_video_id.startswith("app-"):
        raise HTTPException(409, "This video was found through YouTube's suggestions and has not been identified "
                                 "with the YouTube API yet, so a comment cannot be posted on it")
    campaign = db.get(Campaign, d.campaign_id)
    assert campaign is not None
    now = utcnow()
    start, end = local_day_bounds(campaign.settings, now)
    posted_today = db.scalar(
        select(func.count(CommentDraft.id)).where(
            CommentDraft.campaign_id == d.campaign_id, CommentDraft.posted_at >= start, CommentDraft.posted_at < end
        )
    ) or 0
    limit = campaign.settings.daily_comment_post_limit
    if posted_today >= limit:
        raise HTTPException(429, f"Daily posting limit reached ({limit} per day for this campaign)")
    last = db.scalar(select(func.max(CommentDraft.posted_at)))
    if last is not None and now - last < timedelta(seconds=MIN_SECONDS_BETWEEN_POSTS):
        wait = MIN_SECONDS_BETWEEN_POSTS - int((now - last).total_seconds())
        raise HTTPException(429, f"Please wait {wait}s before posting another comment")

    box = _box()
    d.text = text
    if body and body.note is not None:
        d.reviewer_note = body.note
    try:
        token = oauth.access_token(box.decrypt(acct.refresh_token_encrypted))
        comment_id = oauth.post_comment(token, d.video.youtube_video_id, text)
    except (YouTubeAuthError, SecretBoxError) as exc:
        acct.last_error = str(exc)
        d.post_error = str(exc)
        db.commit()
        raise HTTPException(409, str(exc)) from exc
    except YouTubePostError as exc:
        d.post_error = str(exc)
        activity.record(db, "comment_post_failed", f"Posting comment on '{d.video.title}' failed: {exc}",
                        campaign_id=d.campaign_id, level="warning")
        db.commit()
        raise HTTPException(502, str(exc)) from exc

    d.status = DraftStatus.POSTED
    d.reviewed_at = d.reviewed_at or now
    d.posted_at = now
    d.posted_comment_id = comment_id
    d.posted_channel_title = acct.channel_title
    d.post_error = None
    activity.record(
        db, "comment_posted",
        f"Approved comment posted on '{d.video.title}' as '{acct.channel_title}'",
        campaign_id=d.campaign_id,
        data={"draft_id": d.id, "comment_id": comment_id, "video": d.video.youtube_video_id},
    )
    db.commit()
    return _draft_out(d)
