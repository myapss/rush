"""Connect the user's NexLev account (MCP sign-in) so the worker uses NexLev
MCP under the account's MCP limits instead of the API key's monthly quota."""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent import activity
from app.api.youtube_routes import _page
from app.config import get_settings
from app.db import get_db
from app.models import NexLevConnection, utcnow
from app.runtime import nexlev_redirect_uri
from app.services.crypto import SecretBox, SecretBoxError
from app.services.nexlev_mcp import NexLevAuthError, NexLevOAuth

router = APIRouter(prefix="/api")


class NexLevAccountOut(BaseModel):
    connected: bool
    using: str  # "mcp", "api" or "none": what the next run uses
    api_key_set: bool
    connected_at: datetime | None = None
    expires_at: datetime | None = None
    last_error: str | None = None
    redirect_uri: str


def get_nexlev_oauth() -> NexLevOAuth:
    s = get_settings()
    return NexLevOAuth(s.nexlev_api_url, nexlev_redirect_uri(s), s.token_encryption_key)


def _row(db: Session) -> NexLevConnection | None:
    return db.scalars(select(NexLevConnection).order_by(NexLevConnection.id)).first()


@router.get("/nexlev/account", response_model=NexLevAccountOut)
def nexlev_account(db: Session = Depends(get_db), oauth: NexLevOAuth = Depends(get_nexlev_oauth)):
    s = get_settings()
    row = _row(db)
    connected = bool(row and row.refresh_token_encrypted)
    return NexLevAccountOut(
        connected=connected,
        using="mcp" if connected and s.token_encryption_key else "api" if s.nexlev_api_key else "none",
        api_key_set=bool(s.nexlev_api_key),
        connected_at=row.connected_at if row else None,
        expires_at=row.expires_at if row else None,
        last_error=row.last_error if row else None,
        redirect_uri=oauth.redirect_uri,
    )


@router.post("/nexlev/connect")
def nexlev_connect(db: Session = Depends(get_db), oauth: NexLevOAuth = Depends(get_nexlev_oauth)) -> dict:
    try:
        state = oauth.make_state()
        row = _row(db)
        if row is None or row.redirect_uri != oauth.redirect_uri:
            client_id = oauth.register()
            if row is None:
                row = NexLevConnection(client_id=client_id, redirect_uri=oauth.redirect_uri)
                db.add(row)
            else:
                row.client_id, row.redirect_uri = client_id, oauth.redirect_uri
            db.commit()
        return {"auth_url": oauth.auth_url(row.client_id, state)}
    except NexLevAuthError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/nexlev/oauth/callback", response_class=HTMLResponse)
def nexlev_callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    error_description: str | None = Query(default=None),
    db: Session = Depends(get_db),
    oauth: NexLevOAuth = Depends(get_nexlev_oauth),
):
    if error:
        return _page("NexLev not connected", f"NexLev returned: {error_description or error}", ok=False)
    if not code or not state:
        return _page("NexLev not connected", "Missing code or state.", ok=False)
    row = _row(db)
    if row is None:
        return _page("NexLev not connected", "Start again with Connect NexLev in the dashboard.", ok=False)
    try:
        oauth.check_state(state)
        box = SecretBox(get_settings().token_encryption_key)
        tokens = oauth.exchange_code(row.client_id, code, state)
        if not tokens.refresh_token:
            raise NexLevAuthError("NexLev did not return a refresh token, so the worker could not stay signed in")
    except (NexLevAuthError, SecretBoxError) as exc:
        return _page("NexLev not connected", str(exc), ok=False)
    now = utcnow()
    row.access_token_encrypted = box.encrypt(tokens.access_token)
    row.refresh_token_encrypted = box.encrypt(tokens.refresh_token)
    row.expires_at = now + timedelta(seconds=tokens.expires_in) if tokens.expires_in else None
    row.scope = tokens.scope
    row.connected_at = now
    row.last_error = None
    activity.record(db, "nexlev_connected", "NexLev connected: runs now use NexLev MCP under the account's "
                    "MCP limits instead of the API key")
    db.commit()
    return _page("NexLev connected", "Research runs now use NexLev MCP with your NexLev account.", ok=True)


@router.delete("/nexlev/account")
def nexlev_disconnect(db: Session = Depends(get_db)) -> dict:
    row = _row(db)
    if row is not None:
        db.delete(row)
        activity.record(db, "nexlev_disconnected", "NexLev sign-in removed")
        db.commit()
    return {"ok": True}
