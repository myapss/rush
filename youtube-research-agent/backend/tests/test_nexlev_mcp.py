"""NexLev MCP: sign-in (OAuth + PKCE), the JSON-RPC client and the runtime choice."""

import base64
import hashlib
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db import session_factory
from app.models import NexLevConnection, utcnow
from app.services.crypto import SecretBox
from app.services.nexlev import NexLevQuotaError, NexLevYouTube
from app.services.nexlev_mcp import NexLevAuthError, NexLevMCP, NexLevOAuth, StoredNexLevTokens

KEY = "k" * 40
REDIRECT = "https://dash.example/api/nexlev/oauth/callback"

SEARCH = {"query": "q", "results": [
    {"type": "video", "videoId": "nb0UiAlHd6o", "title": "Billionaire's Daughter PRETENDS To Be Poor",
     "channelTitle": "De Royalz Klan Tales", "channelId": "UCrsU52HYhwALVjEqb8SkMCw", "viewCount": "142282",
     "duration": "2:16:56", "isLive": False},
    {"type": "channel", "channelId": "UCx"},
]}
DETAILS = {"id": "dQw4w9WgXcQ", "title": "Never Gonna", "lengthSeconds": "213", "viewCount": "1846630099",
           "likeCount": "19540145", "channelId": "UCuAXFkgsw1L7xaCfnd5JJOw", "keywords": ["80s"],
           "publishedAt": "2009-10-24T23:57:33-07:00"}
SIMILAR = {"videos": [{"videoId": "dBdwSvLdrg8", "title": "RICH LADY LEFT HER HOME", "similarity_score": 84,
                       "type": "video", "lengthText": "2:44:21", "viewCount": "203379"},
                      {"videoId": "nb0UiAlHd6o", "title": "the seed itself", "type": "video"}]}
TRANSCRIPT = {"videoId": "dQw4w9WgXcQ", "transcript": [{"text": "We're no strangers"}, {"text": "to love"}]}
COMMENTS = {"data": [{"textDisplay": "Great story"}, {"textDisplay": ""}]}


class FakeMCPServer:
    """NexLev's MCP endpoint: initialize, notifications, tools/call (JSON or SSE)."""

    def __init__(self, sse=False, valid_token="tok-1", tool_error: str | None = None):
        self.sse = sse
        self.valid_token = valid_token
        self.tool_error = tool_error
        self.calls: list[tuple[str, dict]] = []
        self.tokens_seen: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        token = request.headers["authorization"].removeprefix("Bearer ")
        self.tokens_seen.append(token)
        if token != self.valid_token:
            return httpx.Response(401, json={"error": "invalid_token"})
        msg = json.loads(request.content)
        if "id" not in msg:
            return httpx.Response(202)
        if msg["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": "x"}},
                                  headers={"mcp-session-id": "sess-1"})
        assert request.headers.get("mcp-session-id") == "sess-1"
        name, args = msg["params"]["name"], msg["params"]["arguments"]
        self.calls.append((name, args))
        if self.tool_error:
            result = {"isError": True, "content": [{"type": "text", "text": self.tool_error}]}
        else:
            doc = {"youtube_search": SEARCH, "youtube_video_details": DETAILS, "get_similar_videos": SIMILAR,
                   "get_video_transcript": TRANSCRIPT, "youtube_video_comments": COMMENTS}[name]
            result = {"content": [{"type": "text", "text": "Here you go."}, {"type": "text", "text": json.dumps(doc)}]}
        reply = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
        if self.sse:
            return httpx.Response(200, text=f"event: message\ndata: {json.dumps(reply)}\n\n",
                                  headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=reply)


class FixedTokens:
    def __init__(self, tokens):
        self.tokens = list(tokens)
        self.stale_seen = []

    def access_token(self, stale=None):
        if stale is not None:
            self.stale_seen.append(stale)
            self.tokens.pop(0)
        return self.tokens[0]


def mcp(server, tokens=("tok-1",)):
    return NexLevMCP(FixedTokens(tokens), "https://nexlev.example", transport=httpx.MockTransport(server))


@pytest.mark.parametrize("sse", [False, True])
def test_mcp_client_reads_tools_like_the_rest_api(sse):
    server = FakeMCPServer(sse=sse)
    client = mcp(server)
    videos = client.search("poor girl rich school", 10, recent=False)
    assert [v.video_id for v in videos] == ["nb0UiAlHd6o"]
    assert videos[0].duration_seconds == 2 * 3600 + 16 * 60 + 56
    assert client.details("dQw4w9WgXcQ").like_count == 19540145
    assert [v.video_id for v in client.similar_videos("nb0UiAlHd6o", 10)] == ["dBdwSvLdrg8"]
    assert client.transcript("dQw4w9WgXcQ") == "We're no strangers to love"
    assert client.comments("dQw4w9WgXcQ") == ["Great story"]
    assert client.calls == 5
    assert server.calls[0] == ("youtube_search", {"query": "poor girl rich school", "type": "video",
                                                  "sort_by": "relevance"})


def test_mcp_client_refreshes_a_refused_token_once():
    server = FakeMCPServer(valid_token="tok-2")
    tokens = FixedTokens(["tok-1", "tok-2"])
    client = NexLevMCP(tokens, "https://nexlev.example", transport=httpx.MockTransport(server))
    assert client.details("dQw4w9WgXcQ").title == "Never Gonna"
    assert tokens.stale_seen == ["tok-1"]


def test_mcp_limit_errors_are_quota_errors_and_fall_back_to_youtube():
    server = FakeMCPServer(tool_error="rate_limited: daily limit reached for youtube_search")
    client = mcp(server)
    with pytest.raises(NexLevQuotaError):
        client.search("q", 5, recent=False)

    class Fallback:
        units_used = 0

        def search(self, query, max_results, order="relevance", published_after=None):
            return ["FALLBACK001"]

    yt = NexLevYouTube(client, Fallback())
    assert yt.search("q", 5) == ["FALLBACK001"]
    assert "rate_limited" in yt.errors[0]


def oauth_server(log):
    def handle(request: httpx.Request) -> httpx.Response:
        log.append(request)
        if request.url.path == "/api/mcp/oauth/register":
            body = json.loads(request.content)
            assert body["redirect_uris"] == [REDIRECT] and body["token_endpoint_auth_method"] == "none"
            return httpx.Response(201, json={"client_id": "client-123"})
        if request.url.path == "/api/mcp/oauth/token":
            form = parse_qs(request.content.decode())
            if form["grant_type"] == ["authorization_code"]:
                return httpx.Response(200, json={"access_token": "acc-1", "refresh_token": "ref-1",
                                                 "expires_in": 3600, "scope": "openid"})
            if form["refresh_token"] == ["ref-1"]:
                return httpx.Response(200, json={"access_token": "acc-2", "refresh_token": "ref-2",
                                                 "expires_in": 3600})
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(404)
    return handle


def make_oauth(log):
    return NexLevOAuth("https://nexlev.example", REDIRECT, KEY, transport=httpx.MockTransport(oauth_server(log)))


def test_oauth_uses_pkce_and_a_signed_state():
    log = []
    oauth = make_oauth(log)
    state = oauth.make_state()
    url = urlparse(oauth.auth_url("client-123", state))
    q = parse_qs(url.query)
    expected = base64.urlsafe_b64encode(hashlib.sha256(oauth.verifier(state).encode()).digest()).decode().rstrip("=")
    assert url.path == "/api/mcp/oauth/authorize"
    assert q["code_challenge"] == [expected] and q["code_challenge_method"] == ["S256"]
    assert q["resource"] == ["https://nexlev.example/api/mcp"]
    oauth.check_state(state)
    with pytest.raises(NexLevAuthError):
        oauth.check_state(state[:-2] + "xx")
    oauth.exchange_code("client-123", "code-1", state)
    form = parse_qs(log[-1].content.decode())
    assert form["code_verifier"] == [oauth.verifier(state)]


def test_connect_and_callback_store_encrypted_tokens(client, monkeypatch):
    import app.api.nexlev_routes as nr

    monkeypatch.setattr(get_settings(), "token_encryption_key", KEY)
    monkeypatch.setattr(get_settings(), "nexlev_api_key", None)
    log = []
    client.app.dependency_overrides[nr.get_nexlev_oauth] = lambda: make_oauth(log)

    assert client.get("/api/nexlev/account").json()["using"] == "none"
    url = client.post("/api/nexlev/connect").json()["auth_url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    page = client.get("/api/nexlev/oauth/callback", params={"code": "code-1", "state": state})
    assert page.status_code == 200 and "NexLev connected" in page.text
    account = client.get("/api/nexlev/account").json()
    assert account["connected"] and account["using"] == "mcp"
    with session_factory()() as db:
        row = db.scalars(select(NexLevConnection)).one()
        assert row.client_id == "client-123"
        assert "ref-1" not in row.refresh_token_encrypted
        assert SecretBox(KEY).decrypt(row.refresh_token_encrypted) == "ref-1"

    # A second connect reuses the registered client
    client.post("/api/nexlev/connect")
    assert sum(1 for r in log if r.url.path.endswith("/register")) == 1

    bad = client.get("/api/nexlev/oauth/callback", params={"code": "c", "state": "1.2.3"})
    assert bad.status_code == 400
    assert client.delete("/api/nexlev/account").json() == {"ok": True}
    assert client.get("/api/nexlev/account").json()["connected"] is False


def _stored(expires_in_s):
    box = SecretBox(KEY)
    with session_factory()() as db:
        db.add(NexLevConnection(client_id="client-123", redirect_uri=REDIRECT,
                                access_token_encrypted=box.encrypt("acc-1"),
                                refresh_token_encrypted=box.encrypt("ref-1"),
                                expires_at=utcnow() + timedelta(seconds=expires_in_s), connected_at=utcnow()))
        db.commit()
    return box


def test_stored_tokens_refresh_when_expired_and_keep_the_rotated_refresh_token():
    box = _stored(30)  # inside the refresh margin
    tokens = StoredNexLevTokens(session_factory(), make_oauth([]), box)
    assert tokens.access_token() == "acc-2"
    with session_factory()() as db:
        row = db.scalars(select(NexLevConnection)).one()
        assert box.decrypt(row.refresh_token_encrypted) == "ref-2"
    assert tokens.access_token() == "acc-2"  # still valid: no second refresh


def test_stored_tokens_record_a_failed_refresh():
    box = _stored(3600)
    tokens = StoredNexLevTokens(session_factory(), make_oauth([]), box)
    assert tokens.access_token() == "acc-1"
    tokens.access_token(stale="acc-1")  # refused by the server: refresh (ref-1 -> acc-2)
    with pytest.raises(NexLevAuthError):
        tokens.access_token(stale="acc-2")  # ref-2 is unknown to the fake server
    with session_factory()() as db:
        assert "invalid_grant" in db.scalars(select(NexLevConnection)).one().last_error


def test_runtime_prefers_the_mcp_sign_in_over_the_api_key(monkeypatch):
    from app import runtime
    from app.services.nexlev import NexLevAPI

    s = get_settings()
    monkeypatch.setattr(s, "token_encryption_key", KEY)
    monkeypatch.setattr(s, "nexlev_api_key", "nlv_test")
    assert isinstance(runtime.build_nexlev(s), NexLevAPI)
    _stored(3600)
    assert isinstance(runtime.build_nexlev(s), NexLevMCP)
    monkeypatch.setattr(s, "nexlev_api_key", None)
    assert isinstance(runtime.build_nexlev(s), NexLevMCP)
