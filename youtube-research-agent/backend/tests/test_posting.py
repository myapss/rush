"""Connecting a YouTube channel and the human "Approve & post" action.
Google's OAuth and YouTube endpoints are simulated with httpx.MockTransport."""

import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import select

from app.db import session_factory
from app.models import YouTubeAccount
from app.services.crypto import SecretBox, SecretBoxError
from app.services.youtube_oauth import SCOPE, YouTubeAuthError, YouTubeOAuth, YouTubePostError

KEY = "k" * 40
SAMPLE_URL = "https://www.youtube.com/watch?v=SAMPLE00001"


class Google:
    """Minimal stand-in for Google's token, channels, commentThreads and revoke endpoints."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.posted: list[dict] = []
        self.comment_error: str | None = None
        self.refresh_ok = True
        self.grant_scope = SCOPE

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url.startswith("https://oauth2.googleapis.com/token"):
            form = parse_qs(request.content.decode())
            if form["grant_type"] == ["authorization_code"]:
                assert form["code"] == ["good-code"]
                return httpx.Response(200, json={"access_token": "at-1", "refresh_token": "rt-secret",
                                                 "scope": self.grant_scope, "expires_in": 3599})
            if not self.refresh_ok:
                return httpx.Response(400, json={"error": "invalid_grant"})
            assert form["refresh_token"] == ["rt-secret"]
            return httpx.Response(200, json={"access_token": "at-2", "expires_in": 3599})
        if url.startswith("https://oauth2.googleapis.com/revoke"):
            return httpx.Response(200)
        if request.url.path == "/youtube/v3/channels":
            return httpx.Response(200, json={"items": [{"id": "UCme", "snippet": {"title": "My Bakery Channel"}}]})
        if request.url.path == "/youtube/v3/commentThreads" and request.method == "POST":
            assert request.headers["authorization"] == "Bearer at-2"
            if self.comment_error:
                return httpx.Response(403, json={"error": {"errors": [{"reason": self.comment_error}]}})
            body = json.loads(request.content)
            self.posted.append(body)
            return httpx.Response(200, json={"id": f"Ugx{len(self.posted)}"})
        return httpx.Response(404)


def make_oauth(google: Google, secret: str | None = KEY) -> YouTubeOAuth:
    return YouTubeOAuth("cid.apps.googleusercontent.com", "csecret", "http://localhost:3000/api/youtube/oauth/callback",
                        secret, http=httpx.Client(transport=httpx.MockTransport(google)))


# ---------------------------------------------------------------- units
def test_auth_url_requests_comment_scope_offline_access():
    url = make_oauth(Google()).auth_url("state-1")
    q = parse_qs(urlparse(url).query)
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert q["scope"] == [SCOPE] and q["access_type"] == ["offline"] and q["prompt"] == ["consent"]
    assert q["redirect_uri"] == ["http://localhost:3000/api/youtube/oauth/callback"] and q["state"] == ["state-1"]


def test_state_is_signed_and_expires():
    oauth = make_oauth(Google())
    state = oauth.make_state(now=1000)
    oauth.check_state(state, now=1100)
    with pytest.raises(YouTubeAuthError, match="expired"):
        oauth.check_state(state, now=1000 + 601)
    with pytest.raises(YouTubeAuthError, match="Invalid"):
        oauth.check_state(state[:-2] + "xx", now=1100)
    with pytest.raises(YouTubeAuthError, match="Invalid"):
        make_oauth(Google(), secret="z" * 40).check_state(state, now=1100)


def test_not_configured_without_client_or_key():
    with pytest.raises(YouTubeAuthError, match="not configured"):
        make_oauth(Google(), secret=None).make_state()


def test_exchange_requires_comment_scope():
    g = Google()
    g.grant_scope = "https://www.googleapis.com/auth/youtube.readonly"
    with pytest.raises(YouTubeAuthError, match="not granted"):
        make_oauth(g).exchange_code("good-code")


def test_post_comment_request_and_errors():
    g = Google()
    oauth = make_oauth(g)
    assert oauth.post_comment("at-2", "abcdefghijk", "Does the hydration change for rye?") == "Ugx1"
    assert g.posted == [{"snippet": {"videoId": "abcdefghijk",
                                     "topLevelComment": {"snippet": {"textOriginal": "Does the hydration change for rye?"}}}}]
    post = [r for r in g.requests if r.method == "POST"][-1]
    assert post.url.params["part"] == "snippet"
    g.comment_error = "commentsDisabled"
    with pytest.raises(YouTubePostError, match="turned off"):
        oauth.post_comment("at-2", "abcdefghijk", "x")


def test_secret_box():
    box = SecretBox(KEY)
    enc = box.encrypt("rt-secret")
    assert "rt-secret" not in enc and box.decrypt(enc) == "rt-secret"
    with pytest.raises(SecretBoxError):
        SecretBox("z" * 40).decrypt(enc)
    with pytest.raises(SecretBoxError):
        SecretBox("short")
    with pytest.raises(SecretBoxError):
        SecretBox(None)


# ---------------------------------------------------------------- API flow
@pytest.fixture
def google(client, clock, monkeypatch):
    import app.api.youtube_routes as yr
    from app.config import get_settings

    g = Google()
    monkeypatch.setattr(get_settings(), "token_encryption_key", KEY)
    monkeypatch.setattr(yr, "utcnow", clock)
    client.app.dependency_overrides[yr.get_oauth] = lambda: make_oauth(g)
    return g


def _connect(client) -> None:
    auth_url = client.post("/api/youtube/connect").json()["auth_url"]
    state = parse_qs(urlparse(auth_url).query)["state"][0]
    r = client.get("/api/youtube/oauth/callback", params={"code": "good-code", "state": state})
    assert r.status_code == 200 and "My Bakery Channel" in r.text


def _drafts(client) -> tuple[int, list[dict]]:
    r = client.post("/api/campaigns", json={"niche": "sourdough baking", "sample_url": SAMPLE_URL})
    cid = r.json()["id"]
    client.post(f"/api/campaigns/{cid}/start")
    drafts = client.get(f"/api/campaigns/{cid}/drafts").json()
    assert len(drafts) >= 2
    return cid, drafts


def test_connect_stores_encrypted_token(client, google):
    acct = client.get("/api/youtube/account").json()
    assert acct["configured"] and not acct["connected"]
    _connect(client)
    acct = client.get("/api/youtube/account").json()
    assert acct["connected"] and acct["channel_title"] == "My Bakery Channel"
    with session_factory()() as db:
        row = db.scalars(select(YouTubeAccount)).one()
        assert "rt-secret" not in row.refresh_token_encrypted
        assert SecretBox(KEY).decrypt(row.refresh_token_encrypted) == "rt-secret"


def test_callback_rejects_forged_state(client, google):
    r = client.get("/api/youtube/oauth/callback", params={"code": "good-code", "state": "1.2.3"})
    assert r.status_code == 400 and "Invalid OAuth state" in r.text
    assert not client.get("/api/youtube/account").json()["connected"]
    r = client.get("/api/youtube/oauth/callback", params={"error": "access_denied"})
    assert r.status_code == 400


def test_nothing_is_posted_without_the_human_action(client, google, fakes):
    _connect(client)
    _drafts(client)
    # A whole research session ran: drafts exist, nothing was posted.
    assert google.posted == []


def test_approve_and_post_flow(client, google, clock):
    _connect(client)
    cid, drafts = _drafts(client)
    first, second = drafts[0], drafts[1]

    r = client.post(f"/api/drafts/{first['id']}/post", json={"text": "  Edited: does this work with rye?  "})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "posted" and out["posted_comment_id"] == "Ugx1"
    assert out["text"] == "Edited: does this work with rye?"
    assert out["posted_channel_title"] == "My Bakery Channel"
    assert out["comment_url"] == first["video_url"] + "&lc=Ugx1"
    assert google.posted[0]["snippet"]["topLevelComment"]["snippet"]["textOriginal"] == "Edited: does this work with rye?"

    # Same draft cannot be posted twice
    assert client.post(f"/api/drafts/{first['id']}/post").status_code == 409
    # Spacing between posts
    r = client.post(f"/api/drafts/{second['id']}/post")
    assert r.status_code == 429 and "wait" in r.json()["detail"]
    # Daily cap
    client.put(f"/api/campaigns/{cid}/settings", json={"daily_comment_post_limit": 1})
    clock.advance(minutes=5)
    r = client.post(f"/api/drafts/{second['id']}/post")
    assert r.status_code == 429 and "Daily posting limit" in r.json()["detail"]
    assert len(google.posted) == 1

    posted = client.get(f"/api/campaigns/{cid}/drafts", params={"status": "posted"}).json()
    assert [d["id"] for d in posted] == [first["id"]]
    events = [e["event"] for e in client.get(f"/api/campaigns/{cid}/activity").json()]
    assert "comment_posted" in events


def test_post_requires_connection_and_rejects_rejected_drafts(client, google):
    _, drafts = _drafts(client)
    r = client.post(f"/api/drafts/{drafts[0]['id']}/post")
    assert r.status_code == 409 and "Connect your YouTube channel" in r.json()["detail"]
    _connect(client)
    client.post(f"/api/drafts/{drafts[1]['id']}/reject")
    assert client.post(f"/api/drafts/{drafts[1]['id']}/post").status_code == 409
    assert client.post(f"/api/drafts/{drafts[0]['id']}/post", json={"text": "   "}).status_code == 422
    assert google.posted == []


def test_youtube_error_keeps_draft_pending(client, google):
    _connect(client)
    cid, drafts = _drafts(client)
    google.comment_error = "commentsDisabled"
    r = client.post(f"/api/drafts/{drafts[0]['id']}/post")
    assert r.status_code == 502 and "turned off" in r.json()["detail"]
    pending = {d["id"]: d for d in client.get(f"/api/campaigns/{cid}/drafts").json()}
    assert pending[drafts[0]["id"]]["status"] == "pending"
    assert "turned off" in pending[drafts[0]["id"]]["post_error"]


def test_revoked_grant_reports_reconnect(client, google):
    _connect(client)
    _, drafts = _drafts(client)
    google.refresh_ok = False
    r = client.post(f"/api/drafts/{drafts[0]['id']}/post")
    assert r.status_code == 409 and "reconnect" in r.json()["detail"]
    assert client.get("/api/youtube/account").json()["last_error"]


def test_disconnect_revokes(client, google):
    _connect(client)
    assert client.delete("/api/youtube/account").json() == {"ok": True}
    assert any(str(r.url).startswith("https://oauth2.googleapis.com/revoke") for r in google.requests)
    assert not client.get("/api/youtube/account").json()["connected"]
