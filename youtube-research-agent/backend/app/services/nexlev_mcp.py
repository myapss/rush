"""NexLev through its MCP server, signed in with the user's NexLev account
(https://docs.nexlev.io/docs/mcp/quickstart).

Calls made this way count against the account's MCP limits (per tool per
day, plus a weekly budget across all tools), not the API key's monthly
quota. The dashboard's "Connect NexLev" button runs the OAuth sign-in once:

- the dashboard registers itself as an OAuth client (dynamic registration)
- the user signs in at NexLev and is sent back to /api/nexlev/oauth/callback
- the code is exchanged (PKCE) for an access and a refresh token, stored
  encrypted with TOKEN_ENCRYPTION_KEY
- the worker refreshes the access token when it runs out

Read-only tools used: youtube_search, youtube_channel_outliers,
get_similar_videos, youtube_video_details, youtube_video_comments,
get_video_transcript.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable
from urllib.parse import urlencode

import httpx

from app.services.nexlev import (
    BASE_URL,
    NexLevError,
    NexLevQuotaError,
    _first,
    video_from_details,
    videos_from_outliers,
    videos_from_search,
    videos_from_similar,
)
from app.services.youtube import VideoInfo

log = logging.getLogger(__name__)

MCP_PATH = "/api/mcp"
PROTOCOL_VERSION = "2025-06-18"
SCOPE = "openid profile email"
REFRESH_MARGIN_S = 120


class NexLevAuthError(NexLevError):
    """Not signed in, or the sign-in can no longer be refreshed."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


@dataclass
class NexLevTokenSet:
    access_token: str
    refresh_token: str | None
    expires_in: int | None
    scope: str | None


class NexLevOAuth:
    """OAuth 2.1 with PKCE against NexLev's MCP authorization server.

    The PKCE verifier is derived from the signed state with the server secret,
    so nothing has to be stored between the sign-in link and the callback."""

    def __init__(self, base_url: str, redirect_uri: str, secret: str | None,
                 transport: httpx.BaseTransport | None = None, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.redirect_uri = redirect_uri
        self._secret = hashlib.sha256(b"nexlev-oauth:" + (secret or "").encode()).digest() if secret else None
        self.transport = transport
        self.timeout = timeout

    @property
    def resource(self) -> str:
        return self.base_url + MCP_PATH

    def _require(self) -> bytes:
        if self._secret is None:
            raise NexLevAuthError("TOKEN_ENCRYPTION_KEY is not configured on the API service")
        return self._secret

    def _client(self) -> httpx.Client:
        return httpx.Client(base_url=self.base_url, timeout=self.timeout, transport=self.transport)

    # -- sign-in link -------------------------------------------------------
    def make_state(self, now: float | None = None) -> str:
        payload = f"{int(now or time.time())}.{secrets.token_urlsafe(16)}"
        return payload + "." + _b64(hmac.new(self._require(), payload.encode(), hashlib.sha256).digest())

    def check_state(self, state: str, max_age_s: int = 900, now: float | None = None) -> None:
        try:
            ts, nonce, sig = state.split(".")
        except ValueError as exc:
            raise NexLevAuthError("Invalid sign-in state") from exc
        expected = _b64(hmac.new(self._require(), f"{ts}.{nonce}".encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            raise NexLevAuthError("Invalid sign-in state")
        if (now or time.time()) - int(ts) > max_age_s:
            raise NexLevAuthError("The sign-in link expired; start again from the dashboard")

    def verifier(self, state: str) -> str:
        return _b64(hmac.new(self._require(), b"pkce:" + state.encode(), hashlib.sha256).digest())

    def register(self) -> str:
        """Dynamic client registration: a public client (PKCE, no secret)."""
        with self._client() as c:
            r = c.post("/api/mcp/oauth/register", json={
                "client_name": "YouTube Research Agent",
                "redirect_uris": [self.redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
                "scope": SCOPE,
            })
        if r.status_code >= 400:
            raise NexLevAuthError(f"NexLev refused the client registration ({r.status_code}): {r.text[:200]}")
        client_id = (r.json() or {}).get("client_id")
        if not client_id:
            raise NexLevAuthError("NexLev's client registration returned no client_id")
        return str(client_id)

    def auth_url(self, client_id: str, state: str) -> str:
        challenge = _b64(hashlib.sha256(self.verifier(state).encode()).digest())
        return self.base_url + "/api/mcp/oauth/authorize?" + urlencode({
            "response_type": "code", "client_id": client_id, "redirect_uri": self.redirect_uri,
            "scope": SCOPE, "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
            "resource": self.resource,
        })

    # -- tokens ----------------------------------------------------------------
    def _token(self, form: dict[str, str]) -> NexLevTokenSet:
        with self._client() as c:
            r = c.post("/api/mcp/oauth/token", data=form, headers={"Accept": "application/json"})
        try:
            doc = r.json()
        except ValueError:
            doc = {}
        if r.status_code >= 400 or not isinstance(doc, dict) or not doc.get("access_token"):
            why = doc.get("error_description") or doc.get("error") if isinstance(doc, dict) else None
            raise NexLevAuthError(f"NexLev sign-in failed ({r.status_code}): {why or r.text[:200]}")
        exp = doc.get("expires_in")
        return NexLevTokenSet(doc["access_token"], doc.get("refresh_token"),
                              int(exp) if isinstance(exp, (int, float, str)) and str(exp).isdigit() else None,
                              doc.get("scope"))

    def exchange_code(self, client_id: str, code: str, state: str) -> NexLevTokenSet:
        return self._token({
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
            "client_id": client_id, "code_verifier": self.verifier(state), "resource": self.resource,
        })

    def refresh(self, client_id: str, refresh_token: str) -> NexLevTokenSet:
        return self._token({
            "grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id,
            "resource": self.resource,
        })


class StoredNexLevTokens:
    """Access tokens for the worker, from the encrypted nexlev_connections row.
    Refreshes under a lock so parallel runs do not spend the same (rotating)
    refresh token twice."""

    def __init__(self, session_maker, oauth: NexLevOAuth, box, lock: Callable[[], Any] | None = None,
                 now: Callable | None = None) -> None:
        from app.models import utcnow

        self.sm = session_maker
        self.oauth = oauth
        self.box = box
        self.lock = lock or nullcontext
        self.now = now or utcnow

    def _row(self, db):
        from sqlalchemy import select

        from app.models import NexLevConnection

        return db.scalars(select(NexLevConnection).order_by(NexLevConnection.id)).first()

    def _valid(self, row, stale: str | None) -> str | None:
        if row is None or not row.access_token_encrypted:
            return None
        token = self.box.decrypt(row.access_token_encrypted)
        if token == stale:
            return None
        if row.expires_at is not None and row.expires_at <= self.now() + timedelta(seconds=REFRESH_MARGIN_S):
            return None
        return token

    def access_token(self, stale: str | None = None) -> str:
        """A usable access token. `stale`: one the server just refused."""
        with self.sm() as db:
            token = self._valid(self._row(db), stale)
        if token:
            return token
        with self.lock():
            with self.sm() as db:
                row = self._row(db)
                if row is None or not row.refresh_token_encrypted:
                    raise NexLevAuthError("NexLev is not connected: use Connect NexLev in the dashboard")
                token = self._valid(row, stale)  # another run may have refreshed meanwhile
                if token:
                    return token
                try:
                    fresh = self.oauth.refresh(row.client_id, self.box.decrypt(row.refresh_token_encrypted))
                except NexLevAuthError as exc:
                    row.last_error = f"Refreshing the NexLev sign-in failed: {exc}"[:1000]
                    db.commit()
                    raise
                row.access_token_encrypted = self.box.encrypt(fresh.access_token)
                if fresh.refresh_token:
                    row.refresh_token_encrypted = self.box.encrypt(fresh.refresh_token)
                row.expires_at = self.now() + timedelta(seconds=fresh.expires_in) if fresh.expires_in else None
                row.last_error = None
                db.commit()
                return fresh.access_token


def _sse_messages(text: str) -> list[Any]:
    out, data = [], []
    for line in text.splitlines() + [""]:
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line.strip() and data:
            try:
                out.append(json.loads("\n".join(data)))
            except ValueError:
                pass
            data = []
    return out


def tool_payload(result: dict) -> Any:
    """The JSON a NexLev tool returned: structuredContent, else the first text
    block that parses as JSON (NexLev sends a summary line, then the JSON)."""
    if isinstance(result.get("structuredContent"), (dict, list)):
        return result["structuredContent"]
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            try:
                doc = json.loads(block.get("text") or "")
            except ValueError:
                continue
            if isinstance(doc, (dict, list)):
                return doc
    return {}


def _tool_error(result: dict) -> str:
    texts = [str(b.get("text") or "") for b in result.get("content") or [] if isinstance(b, dict)]
    return " ".join(t for t in texts if t)[:300] or "unknown error"


class NexLevMCP:
    """Same methods as NexLevAPI, over NexLev's MCP server (JSON-RPC over
    streamable HTTP), with the signed-in account's token."""

    via = "mcp"

    def __init__(self, tokens, base_url: str = BASE_URL, timeout: float = 90.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        self.tokens = tokens
        self.url = base_url.rstrip("/") + MCP_PATH
        self.timeout = timeout
        self.transport = transport
        self.calls = 0
        self._session: str | None = None
        self._ids = 0

    # -- transport ---------------------------------------------------------------
    def _send(self, payload: dict, token: str) -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        with httpx.Client(timeout=self.timeout, transport=self.transport) as c:
            return c.post(self.url, json=payload, headers=headers)

    def _exchange(self, payload: dict) -> httpx.Response:
        token = self.tokens.access_token()
        r = self._send(payload, token)
        if r.status_code == 401:
            r = self._send(payload, self.tokens.access_token(stale=token))
            if r.status_code == 401:
                raise NexLevAuthError("NexLev refused the sign-in (401): connect NexLev again in the dashboard")
        return r

    def _rpc(self, method: str, params: dict) -> dict:
        self._ids += 1
        rid = self._ids
        r = self._exchange({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        if r.status_code == 404 and self._session and method != "initialize":
            self._session = None  # the server forgot the session: start a new one
            self._initialize()
            r = self._exchange({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        if r.status_code == 429:
            raise NexLevQuotaError("NexLev MCP limit reached (429)")
        if r.status_code >= 400:
            raise NexLevError(f"NexLev MCP answered {r.status_code}: {r.text[:200]}")
        if method == "initialize" and r.headers.get("mcp-session-id"):
            self._session = r.headers["mcp-session-id"]
        if "text/event-stream" in r.headers.get("content-type", ""):
            messages = _sse_messages(r.text)
        else:
            try:
                doc = r.json()
            except ValueError as exc:
                raise NexLevError("NexLev MCP sent an unreadable answer") from exc
            messages = doc if isinstance(doc, list) else [doc]
        reply = next((m for m in messages if isinstance(m, dict) and m.get("id") == rid), None)
        if reply is None:
            raise NexLevError("NexLev MCP sent no answer to the request")
        if reply.get("error"):
            err = reply["error"]
            msg = str(err.get("message") if isinstance(err, dict) else err)[:300]
            if any(w in msg.lower() for w in ("rate", "limit", "quota")):
                raise NexLevQuotaError(f"NexLev MCP: {msg}")
            raise NexLevError(f"NexLev MCP error: {msg}")
        return reply.get("result") or {}

    def _initialize(self) -> None:
        self._rpc("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                 "clientInfo": {"name": "youtube-research-agent", "version": "1.0"}})
        token = self.tokens.access_token()
        r = self._send({"jsonrpc": "2.0", "method": "notifications/initialized"}, token)
        if r.status_code >= 400 and r.status_code != 405:
            log.info("NexLev MCP did not accept notifications/initialized (%s)", r.status_code)

    def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if self._session is None:
            self._initialize()
        result = self._rpc("tools/call", {"name": name, "arguments": {k: v for k, v in arguments.items()
                                                                      if v is not None}})
        self.calls += 1
        if result.get("isError"):
            msg = _tool_error(result)
            if any(w in msg.lower() for w in ("rate_limited", "rate limit", "limit reached", "quota",
                                              "weekly", "daily limit")):
                raise NexLevQuotaError(f"NexLev MCP {name}: {msg}")
            raise NexLevError(f"NexLev MCP {name}: {msg}")
        return tool_payload(result)

    # -- the NexLevAPI methods ------------------------------------------------------
    def search_videos(self, query: str, sort: str = "relevance", upload_date: str | None = None) -> list[VideoInfo]:
        doc = self.call_tool("youtube_search", {"query": query, "type": "video", "sort_by": sort,
                                                "upload_date": upload_date})
        return videos_from_search(_first(doc))

    def search(self, query: str, max_results: int, recent: bool) -> list[VideoInfo]:
        return self.search_videos(query, "views" if recent else "relevance", "month" if recent else None)[:max_results]

    def channel_outliers(self, channel_id: str, max_results: int) -> list[VideoInfo]:
        doc = self.call_tool("youtube_channel_outliers", {"channel_id": channel_id, "max_videos": 30,
                                                          "min_outlier_threshold": 2.0})
        return videos_from_outliers(_first(doc))[:max_results]

    def similar_videos(self, video_id: str, max_results: int) -> list[VideoInfo]:
        doc = self.call_tool("get_similar_videos", {"videoId": video_id})
        return [v for v in videos_from_similar(doc) if v.video_id != video_id][:max_results]

    def details(self, video_id: str) -> VideoInfo | None:
        return video_from_details(_first(self.call_tool("youtube_video_details", {"video_id": video_id})))

    def comments(self, video_id: str) -> list[str]:
        doc = _first(self.call_tool("youtube_video_comments", {"video_id": video_id, "sort_by": "top"}))
        return [str(c.get("textDisplay") or "").strip()[:500] for c in doc.get("data", []) if c.get("textDisplay")]

    def transcript(self, video_id: str) -> str | None:
        doc = _first(self.call_tool("get_video_transcript", {"videoId": video_id}))
        text = " ".join(str(s.get("text") or "").replace("\n", " ").strip() for s in doc.get("transcript") or [])
        return text[:60_000] or None
