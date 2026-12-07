"""Posting human-approved comments with the official YouTube Data API.

Only used by the dashboard's "Approve & post" action: a person reads the
draft, may edit it, and clicks. The research agent never calls this module.

OAuth 2.0 for web server apps (Google Identity):
  * consent:  https://accounts.google.com/o/oauth2/v2/auth
  * token:    https://oauth2.googleapis.com/token
  * revoke:   https://oauth2.googleapis.com/revoke
Scope `youtube.force-ssl` is the one commentThreads.insert requires.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API_BASE = "https://www.googleapis.com/youtube/v3"
SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"
COMMENT_INSERT_COST = 50  # quota units


class YouTubeAuthError(Exception):
    """Not configured, consent failed, or the stored grant no longer works."""


class YouTubePostError(Exception):
    def __init__(self, message: str, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason


@dataclass
class Channel:
    id: str
    title: str


@dataclass
class Tokens:
    access_token: str
    refresh_token: str | None
    scope: str


class YouTubeOAuth:
    def __init__(self, client_id: str | None, client_secret: str | None, redirect_uri: str,
                 state_secret: str | None, http: httpx.Client | None = None) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self._state_secret = (state_secret or "").encode()
        self._http = http or httpx.Client(timeout=20.0)

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self._state_secret)

    def _require(self) -> None:
        if not self.configured:
            raise YouTubeAuthError(
                "Posting is not configured: set GOOGLE_OAUTH_CLIENT_ID, GOOGLE_OAUTH_CLIENT_SECRET "
                "and TOKEN_ENCRYPTION_KEY"
            )

    # -- consent -------------------------------------------------------------
    def make_state(self, now: float | None = None) -> str:
        """Signed, time-limited state (CSRF protection for the callback)."""
        self._require()
        payload = f"{int(now or time.time())}.{secrets.token_urlsafe(16)}"
        sig = hmac.new(self._state_secret, payload.encode(), hashlib.sha256).digest()
        return payload + "." + base64.urlsafe_b64encode(sig).decode().rstrip("=")

    def check_state(self, state: str, max_age_s: int = 600, now: float | None = None) -> None:
        self._require()
        try:
            ts, nonce, sig = state.split(".")
        except ValueError as exc:
            raise YouTubeAuthError("Invalid OAuth state") from exc
        expected = base64.urlsafe_b64encode(
            hmac.new(self._state_secret, f"{ts}.{nonce}".encode(), hashlib.sha256).digest()
        ).decode().rstrip("=")
        if not hmac.compare_digest(sig, expected):
            raise YouTubeAuthError("Invalid OAuth state")
        if (now or time.time()) - int(ts) > max_age_s:
            raise YouTubeAuthError("The sign-in link expired; start again from the dashboard")

    def auth_url(self, state: str) -> str:
        self._require()
        return AUTH_URL + "?" + urlencode({
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "access_type": "offline",
            "include_granted_scopes": "true",
            "prompt": "consent",
            "state": state,
        })

    def exchange_code(self, code: str) -> Tokens:
        self._require()
        resp = self._http.post(TOKEN_URL, data={
            "code": code, "client_id": self.client_id, "client_secret": self.client_secret,
            "redirect_uri": self.redirect_uri, "grant_type": "authorization_code",
        })
        if resp.status_code != 200:
            raise YouTubeAuthError(f"Google rejected the sign-in ({resp.status_code}): {resp.text[:200]}")
        data = resp.json()
        if SCOPE not in data.get("scope", ""):
            raise YouTubeAuthError("Permission to manage YouTube comments was not granted")
        return Tokens(data["access_token"], data.get("refresh_token"), data.get("scope", ""))

    def access_token(self, refresh_token: str) -> str:
        self._require()
        resp = self._http.post(TOKEN_URL, data={
            "refresh_token": refresh_token, "client_id": self.client_id,
            "client_secret": self.client_secret, "grant_type": "refresh_token",
        })
        if resp.status_code != 200:
            raise YouTubeAuthError(
                "The YouTube connection no longer works (access revoked or expired); reconnect it "
                f"({resp.status_code})"
            )
        return resp.json()["access_token"]

    def revoke(self, token: str) -> None:
        try:
            self._http.post(REVOKE_URL, data={"token": token})
        except httpx.HTTPError:
            pass  # best effort; the stored grant is deleted regardless

    # -- API -----------------------------------------------------------------
    def my_channel(self, access_token: str) -> Channel:
        resp = self._http.get(f"{API_BASE}/channels", params={"part": "snippet", "mine": "true"},
                              headers={"Authorization": f"Bearer {access_token}"})
        if resp.status_code != 200:
            raise YouTubeAuthError(f"Could not read your channel ({resp.status_code})")
        items = resp.json().get("items", [])
        if not items:
            raise YouTubeAuthError("This Google account has no YouTube channel; create one before posting")
        return Channel(items[0]["id"], items[0]["snippet"]["title"])

    def post_comment(self, access_token: str, video_id: str, text: str) -> str:
        """commentThreads.insert; returns the new comment thread id."""
        resp = self._http.post(
            f"{API_BASE}/commentThreads",
            params={"part": "snippet"},
            headers={"Authorization": f"Bearer {access_token}"},
            json={"snippet": {"videoId": video_id, "topLevelComment": {"snippet": {"textOriginal": text}}}},
        )
        if resp.status_code in (200, 201):
            return resp.json()["id"]
        reason = ""
        try:
            errors = resp.json().get("error", {}).get("errors", [])
            reason = errors[0].get("reason", "") if errors else ""
        except ValueError:
            pass
        messages = {
            "commentsDisabled": "Comments are turned off on this video",
            "quotaExceeded": "YouTube API quota is used up for today",
            "forbidden": "YouTube refused the comment (channel not allowed to comment here)",
            "ineligibleAccount": "This account cannot comment (it needs a YouTube channel)",
            "processingFailure": "YouTube could not process the comment; try again later",
        }
        raise YouTubePostError(messages.get(reason, f"YouTube API {resp.status_code} {reason}".strip()), reason)
