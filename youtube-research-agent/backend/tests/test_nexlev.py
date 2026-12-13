"""NexLev as a video source."""

import json

import httpx
import pytest
from sqlalchemy import select

from app.db import session_factory
from app.models import ActivityLog, DiscoveredVideo
from app.services.nexlev import (
    NexLevError, NexLevMCP, NexLevPlanError, parse_clock, videos_from_outliers, videos_from_search,
)
from app.services.youtube import VideoInfo
from tests.test_suggestions import quota_used_campaign

# Shapes as NexLev returned them in a real call.
SEARCH = {"query": "q", "results": [
    {"type": "video", "videoId": "4embgTAi0eA", "title": "Rich Girls Humiliated Her at Graduation", "channelTitle":
     "QueenDrama-us", "channelId": "UC8Lz38Ler1Q1-8mBlMYMPjg", "description": "d", "viewCount": "292349",
     "publishedTime": "2w ago", "duration": "56:07", "isLive": False},
    {"type": "video", "videoId": "zNM0eQ4g31s", "title": "[FULL] Rich Students Targeted a Scholarship Girl",
     "channelTitle": "Hot Drama11", "channelId": "N/A", "viewCount": "993", "duration": "1:38:06", "isLive": False},
    {"type": "channel", "videoId": "", "title": "A channel"},
]}
OUTLIERS = {"videos": [
    {"videoId": "mgMagdeRQ8Q", "videoTitle": "Billionaire Bet Her Friends the Janitor Would Steal Her Wallet",
     "channelTitle": "Pearl Stories", "ytChannelId": "UC5UWss8c9xKDpZBu2FtUsYA", "videoLengthSeconds": 2868,
     "videoViews": 255233, "outlierScore": 66.29, "channelSubCount": 10300, "language": "english",
     "videoPublishedAt": "2026-10-03T03:00:05.000Z", "videoThumbnail": "https://i.ytimg.com/vi/mgMagdeRQ8Q/hq720.jpg"},
]}


def test_parsing():
    assert parse_clock("56:07") == 3367 and parse_clock("1:38:06") == 5886 and parse_clock("soon") is None
    s = videos_from_search(SEARCH)
    assert [(v.video_id, v.duration_seconds, v.view_count) for v in s] == [
        ("4embgTAi0eA", 3367, 292349), ("zNM0eQ4g31s", 5886, 993)]
    assert s[1].channel_id is None
    o = videos_from_outliers(OUTLIERS)[0]
    assert (o.video_id, o.duration_seconds, o.language) == ("mgMagdeRQ8Q", 2868, "en")
    assert "outlier score 66.29" in o.description


def _server(answer, sse=False, log=None):
    def handler(request: httpx.Request) -> httpx.Response:
        msg = json.loads(request.content)
        if log is not None:
            log.append((msg.get("method"), request.headers.get("authorization"), request.headers.get("mcp-session-id")))
        if "id" not in msg:
            return httpx.Response(202)
        if msg["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": "2025-06-18"}},
                                  headers={"Mcp-Session-Id": "abc"})
        body = {"jsonrpc": "2.0", "id": msg["id"], "result": answer(msg["params"])}
        if sse:
            return httpx.Response(200, text=f"event: message\ndata: {json.dumps(body)}\n\n",
                                  headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=body)
    return httpx.MockTransport(handler)


@pytest.mark.parametrize("sse", [False, True])
def test_client_speaks_mcp(sse):
    log = []
    text = "YouTube search found 2 videos.\n" + json.dumps(SEARCH)
    client = NexLevMCP("https://nexlev.example/mcp", "KEY", transport=_server(
        lambda p: {"content": [{"type": "text", "text": text}]}, sse=sse, log=log))
    videos = client.search("rich school", 10, recent=True)
    assert [v.video_id for v in videos] == ["4embgTAi0eA", "zNM0eQ4g31s"]
    assert [m for m, _, _ in log] == ["initialize", "notifications/initialized", "tools/call"]
    assert all(auth == "Bearer KEY" for _, auth, _ in log)
    assert log[-1][2] == "abc"  # the session id is sent back
    client.outliers("rich school drama", 5)  # same session, no second initialize
    assert [m for m, _, _ in log].count("initialize") == 1


def test_plan_and_key_errors():
    denied = NexLevMCP("https://n/mcp", "K", transport=_server(lambda p: {"isError": True, "content": [
        {"type": "text", "text": "ACCESS DENIED\n\nThe tool is not available on your current plan (FREE)."}]}))
    with pytest.raises(NexLevPlanError):
        denied.outliers("x", 5)
    bad_key = NexLevMCP("https://n/mcp", "K", transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    with pytest.raises(NexLevError, match="NEXLEV_API_KEY"):
        bad_key.search("x", 5, recent=False)


class FakeNexLev:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    def _v(self, vid, title, duration=1500):
        return VideoInfo(video_id=vid, title=title, duration_seconds=duration, language="en")

    def search(self, query, max_results, recent):
        self.calls.append(("search", query))
        if self.fail:
            raise self.fail
        return [self._v("NXSEARCH001", f"{query} full story"), self._v("NXSHORT0001", "Quick clip #shorts", 40)]

    def outliers(self, topic, max_results):
        self.calls.append(("outliers", topic))
        return [self._v("NXOUTLIER01", "Viral sourdough story")]


def _rows(cid):
    with session_factory()() as db:
        return {v.youtube_video_id: v for v in db.scalars(select(DiscoveredVideo).where(DiscoveredVideo.campaign_id == cid))}


def _events(cid, event):
    with session_factory()() as db:
        return [a.message for a in db.scalars(select(ActivityLog).where(
            ActivityLog.campaign_id == cid, ActivityLog.event == event))]


def test_nexlev_finds_videos_when_the_youtube_quota_is_used_up(client, agent, fakes, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client, nexlev_discovery=True, skip_shorts=True)
    agent.nexlev = FakeNexLev()
    units = fakes["youtube"].units_used
    agent.run_session(cid)
    rows = _rows(cid)
    assert {"NXSEARCH001", "NXOUTLIER01", "NXSHORT0001"} <= set(rows)
    assert rows["NXSEARCH001"].discovered_via == "nexlev"
    assert "campaign's filters" in (rows["NXSHORT0001"].triage_reason or "")  # filters still apply
    assert agent.nexlev.calls[0][0] == "outliers"
    assert fakes["youtube"].units_used - units <= 2  # no YouTube searches
    assert any("NexLev viral outliers" in m for m in _events(cid, "nexlev_search"))


def test_nexlev_is_off_unless_turned_on_and_respects_its_daily_cap(client, agent, fakes, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client)
    agent.nexlev = FakeNexLev()
    agent.run_session(cid)
    assert agent.nexlev.calls == []
    client.put(f"/api/campaigns/{cid}/settings", json={"nexlev_discovery": True, "daily_nexlev_searches": 1})
    agent.run_session(cid)
    agent.run_session(cid)
    assert len(agent.nexlev.calls) == 1


def test_nexlev_failure_does_not_stop_the_session(client, agent, fakes, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client, nexlev_discovery=True)
    agent.nexlev = FakeNexLev(fail=NexLevError("NexLev answered 503"))
    agent.run_session(cid)
    assert any("continuing without it" in m for m in _events(cid, "nexlev_error"))
    with session_factory()() as db:
        from app.models import ResearchSession
        s = db.scalars(select(ResearchSession).where(ResearchSession.campaign_id == cid)).all()[-1]
        assert s.status.value == "completed"
