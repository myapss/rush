"""NexLev as a video source."""

import json

import httpx
import pytest
from sqlalchemy import select

from app.db import session_factory
from app.models import ActivityLog, DiscoveredVideo
from app.services.nexlev import NexLevAPI, NexLevError, NexLevQuotaError, parse_clock, videos_from_outliers, videos_from_search
from app.services.youtube import VideoInfo
from tests.test_suggestions import quota_used_campaign

# Shapes from the NexLev API reference (docs.nexlev.io/docs/api/youtube-search, .../channel-content).
SEARCH = {"query": "q", "continuation": None, "resultCount": 3, "source": "primary", "results": [
    {"type": "video", "videoId": "4embgTAi0eA", "title": "Rich Girls Humiliated Her at Graduation", "channelTitle":
     "QueenDrama-us", "channelId": "UC8Lz38Ler1Q1-8mBlMYMPjg", "description": "d", "viewCount": "292349",
     "publishedTime": "2w ago", "duration": "56:07", "isLive": False,
     "thumbnail": [{"url": "https://i.ytimg.com/vi/4embgTAi0eA/hq720.jpg", "width": 720, "height": 404}]},
    {"type": "video", "videoId": "zNM0eQ4g31s", "title": "[FULL] Rich Students Targeted a Scholarship Girl",
     "channelTitle": "Hot Drama11", "channelId": "UC8QVXfjZG8d8JpmMwEkwSCQ", "viewCount": "993", "duration": "1:38:06",
     "isLive": False},
    {"type": "channel", "channelId": "UCx", "title": "A channel"},
]}
OUTLIERS = {"channelId": "UC5UWss8c9xKDpZBu2FtUsYA", "channelInfo": {"title": "Pearl Stories", "avgViews": 38563},
            "outliers": [{"type": "video", "videoId": "mgMagdeRQ8Q", "title": "Billionaire Bet Her Friends the Janitor",
                          "description": "A story", "viewCount": "255,233 views", "publishedAt": "2026-10-03T00:00:00Z",
                          "lengthText": "47:48", "outlierScore": "6.6x"}],
            "totalOutliers": 1, "msg": "Success"}


def test_parsing():
    assert parse_clock("56:07") == 3367 and parse_clock("1:38:06") == 5886 and parse_clock("soon") is None
    s = videos_from_search(SEARCH)
    assert [(v.video_id, v.duration_seconds, v.view_count) for v in s] == [
        ("4embgTAi0eA", 3367, 292349), ("zNM0eQ4g31s", 5886, 993)]
    assert s[0].thumbnail_url.endswith("hq720.jpg")
    o = videos_from_outliers(OUTLIERS)[0]
    assert (o.video_id, o.duration_seconds, o.view_count, o.channel_title) == ("mgMagdeRQ8Q", 2868, 255233, "Pearl Stories")
    assert o.description.startswith("NexLev outlier: 6.6x")


def _api(routes, log=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if log is not None:
            log.append((request.url.path, dict(request.url.params), request.headers.get("authorization")))
        status, body = routes[request.url.path]
        return httpx.Response(status, json=body)
    return NexLevAPI("KEY", "https://prod.dashboard.nexlev.io", transport=httpx.MockTransport(handler))


def test_client_calls_the_documented_endpoints():
    log = []
    api = _api({"/api/external/youtube/search": (200, SEARCH), "/api/external/channels/outliers": (200, OUTLIERS)}, log)
    assert [v.video_id for v in api.search("rich school", 10, recent=True)] == ["4embgTAi0eA", "zNM0eQ4g31s"]
    assert log[-1] == ("/api/external/youtube/search",
                       {"query": "rich school", "type": "video", "sortBy": "views", "uploadDate": "month"}, "Bearer KEY")
    api.search("rich school", 10, recent=False)
    assert log[-1][1] == {"query": "rich school", "type": "video", "sortBy": "relevance"}  # camelCase, no unknown params
    assert [v.video_id for v in api.channel_outliers("UC5UWss8c9xKDpZBu2FtUsYA", 10)] == ["mgMagdeRQ8Q"]
    assert log[-1][1] == {"id": "UC5UWss8c9xKDpZBu2FtUsYA", "maxVideos": "30", "minOutlierThreshold": "2.0"}


@pytest.mark.parametrize("status,error,match", [
    (401, NexLevError, "NEXLEV_API_KEY"), (403, NexLevError, "NexLev Pro"), (429, NexLevQuotaError, "quota"),
])
def test_errors(status, error, match):
    api = _api({"/api/external/youtube/search": (status, {"error": "x"})})
    with pytest.raises(error, match=match):
        api.search("x", 5, recent=False)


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

    def channel_outliers(self, channel_id, max_results):
        self.calls.append(("outliers", channel_id))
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
    assert {"NXSEARCH001", "NXSHORT0001"} <= set(rows)
    assert rows["NXSEARCH001"].discovered_via == "nexlev"
    assert "campaign's filters" in (rows["NXSHORT0001"].triage_reason or "")  # filters still apply
    assert fakes["youtube"].units_used - units <= 2  # no YouTube searches


def test_nexlev_checks_the_breakout_videos_of_saved_channels(client, agent, fakes, dispatcher):
    from app.models import Decision
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client, nexlev_discovery=True)
    with session_factory()() as db:
        from datetime import datetime, timezone
        db.add(DiscoveredVideo(campaign_id=cid, youtube_video_id="SAVED000001", url="u", title="A saved story",
                               channel_id="UCsavedchannel0000000001", decision=Decision.SAVE, search_query="q",
                               discovered_at=datetime.now(timezone.utc)))
        db.commit()
    agent.nexlev = FakeNexLev()
    agent.run_session(cid)
    assert agent.nexlev.calls[0] == ("outliers", "UCsavedchannel0000000001")
    assert "NXOUTLIER01" in _rows(cid)
    agent.run_session(cid)  # the same channel is not asked for again within a week
    assert [c for c in agent.nexlev.calls if c[0] == "outliers"] == [("outliers", "UCsavedchannel0000000001")]


def test_nexlev_is_off_unless_turned_on_and_respects_its_daily_cap(client, agent, fakes, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client)
    agent.nexlev = FakeNexLev()
    agent.run_session(cid)
    assert agent.nexlev.calls == []
    client.put(f"/api/campaigns/{cid}/settings", json={"nexlev_discovery": True, "daily_nexlev_searches": 1,
                                                        "queries_per_session": 3})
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


# --- NexLev doing the YouTube API's reading work -------------------------------------------

from app.services.nexlev import NexLevYouTube  # noqa: E402
from tests.fakes import FakeYouTube  # noqa: E402

DETAILS = [{"id": "mgMagdeRQ8Q", "title": "Billionaire Bet Her Friends the Janitor", "lengthSeconds": "2868",
            "keywords": ["drama", "story"], "channelTitle": "Pearl Stories", "channelId": "UC5UWss8c9xKDpZBu2FtUsYA",
            "description": "A story", "viewCount": "255233", "likeCount": "4100", "isLiveContent": False,
            "publishedAt": "2026-10-03T00:00:00Z"}]
COMMENTS = {"commentsCount": 2, "continuation": None, "data": [{"textDisplay": "Loved the ending"},
                                                                  {"textDisplay": "Part 2 please"}]}
TRANSCRIPT = [{"id": "mgMagdeRQ8Q", "selected": True, "transcript": [
    {"startMs": 0, "endMs": 2000, "startTime": "0:00", "text": "She walked in"},
    {"startMs": 2000, "endMs": 4000, "startTime": "0:02", "text": "and everyone\nlaughed"}]}]
ROUTES = {"/api/external/youtube/search": (200, SEARCH), "/api/external/videos/details": (200, DETAILS),
          "/api/external/videos/comments": (200, COMMENTS), "/api/external/videos/transcript": (200, TRANSCRIPT)}


def test_nexlev_does_the_reading_and_youtube_spends_nothing():
    log, yt = [], FakeYouTube()
    client = NexLevYouTube(_api(ROUTES, log), fallback=yt)
    ids = client.search("rich school", 10, order="date")
    assert ids == ["4embgTAi0eA", "zNM0eQ4g31s"]
    assert log[-1][1] == {"query": "rich school", "type": "video", "sortBy": "date"}
    calls = len(log)
    assert [v.duration_seconds for v in client.get_videos(ids)] == [3367, 5886]
    assert len(log) == calls  # search results are reused: no details request
    info = client.get_videos(["mgMagdeRQ8Q"])[0]
    assert (info.duration_seconds, info.like_count, info.tags) == (2868, 4100, ["drama", "story"])
    assert client.top_comments("mgMagdeRQ8Q") == ["Loved the ending", "Part 2 please"]
    assert client.transcript("mgMagdeRQ8Q") == "She walked in and everyone laughed"
    assert client.units_used == 0 and yt.searches == [] and client.nexlev_calls == len(log) == 4


def test_youtube_api_takes_over_when_nexlev_fails():
    yt = FakeYouTube()
    client = NexLevYouTube(_api({p: (429, {}) for p in ROUTES}), fallback=yt)
    ids = client.search("sourdough", 3)
    assert len(ids) == 3 and yt.searches == [("sourdough", "relevance")]
    assert [v.video_id for v in client.get_videos(ids)] == ids
    assert client.transcript(ids[0]) is None
    assert client.units_used == yt.units_used > 0
    assert len(client.errors) == 5 and "429" in client.errors[0]


def test_agent_uses_nexlev_transcripts_and_does_not_search_twice(client, agent, fakes, dispatcher):
    from tests.test_suggestions import create
    dispatcher.run_sessions_inline = False
    cid = create(client)
    client.put(f"/api/campaigns/{cid}/settings", json={"nexlev_discovery": True, "analyses_per_session": 2})
    client.post(f"/api/campaigns/{cid}/start")
    log = []
    agent.youtube = NexLevYouTube(_api(ROUTES, log), fallback=fakes["youtube"])
    agent.nexlev = FakeNexLev()
    agent.run_session(cid)
    assert fakes["youtube"].searches == []
    assert agent.nexlev.calls == []  # the main search already went through NexLev
    assert "4embgTAi0eA" in _rows(cid)
    assert "She walked in and everyone laughed" in fakes["brain"].transcripts.values()
    assert any(m.startswith("NexLev API: ") for m in _events(cid, "nexlev_usage"))


# --- NexLev in suggestions mode ----------------------------------------------------------------

class IdentifyingNexLev(FakeNexLev):
    """Finds each suggestion card's real video; 'Shaping a batard' is a Short."""

    def search(self, query, max_results, recent):
        self.calls.append(("search", query))
        vid = ("REAL" + str(abs(hash(query)))[:7]).ljust(11, "0")[:11]
        return [VideoInfo(video_id=vid, title=query, channel_title="Baker",
                          duration_seconds=40 if "batard" in query else 602, comment_count=3)]

    def similar_videos(self, video_id, max_results):
        self.calls.append(("similar", video_id))
        return [self._v("NXSIMILAR01", "Another sourdough story")]


def test_suggestions_every_session_identify_each_pick_with_nexlev(client, agent, fakes, dispatcher):
    from tests.test_suggestions import GRAPH, SuggestDevice, suggested_rows
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client, suggestions_every_session=True, nexlev_discovery=True, skip_shorts=True,
                              daily_nexlev_searches=0)
    agent.device = SuggestDevice(GRAPH)
    agent.nexlev = IdentifyingNexLev()
    agent.run_session(cid)
    rows = suggested_rows(cid)
    assert [r.title for r in rows] == ["Sourdough starter day 1"]  # the batard Short was ruled out before the tap
    assert rows[0].youtube_video_id.startswith("REAL") and rows[0].channel_title == "Baker"
    assert any("identified with NexLev before the tap" in m for m in _events(cid, "suggestions"))
    assert any("Not tapped after the NexLev check" in m and "batard" in m for m in _events(cid, "suggestions"))


def test_similar_videos_of_a_saved_video_once_a_day_cap(client, agent, fakes, dispatcher):
    from datetime import datetime, timezone

    from app.models import Decision
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client, nexlev_discovery=True, daily_nexlev_similar=1)
    with session_factory()() as db:
        db.add(DiscoveredVideo(campaign_id=cid, youtube_video_id="SAVED000001", url="u", title="A saved story",
                               decision=Decision.SAVE, search_query="q", discovered_at=datetime.now(timezone.utc)))
        db.commit()
    agent.nexlev = IdentifyingNexLev()
    agent.run_session(cid)
    agent.run_session(cid)
    assert [c for c in agent.nexlev.calls if c[0] == "similar"] == [("similar", "SAVED000001")]
    assert _rows(cid)["NXSIMILAR01"].discovered_via == "nexlev"
    assert any("similar to saved 'A saved story'" in m for m in _events(cid, "nexlev_similar"))


def test_similar_videos_request_is_a_post():
    log = []

    def handler(request):
        log.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json=[{"type": "video", "videoId": "aB3cD4eF5gH", "title": "Similar",
                                          "similarity_score": 85, "lengthText": "15:42", "viewCount": "145230"}])
    api = NexLevAPI("KEY", transport=httpx.MockTransport(handler))
    v = api.similar_videos("xIL0ssyMh1k", 5)[0]
    assert log == [("POST", "/api/external/similar-videos/videos", {"videoId": "xIL0ssyMh1k"})]
    assert (v.video_id, v.duration_seconds, v.view_count) == ("aB3cD4eF5gH", 942, 145230)


def test_nexlev_search_runs_when_the_youtube_budget_is_spent(client, agent, fakes, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client)
    agent.youtube = NexLevYouTube(_api(ROUTES), fallback=fakes["youtube"])
    agent.run_session(cid)
    assert "4embgTAi0eA" in _rows(cid)
    assert not _events(cid, "discovery_skipped")
    assert fakes["youtube"].searches == []


def test_no_youtube_fallback_search_once_the_budget_is_spent(client, agent, fakes, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client)
    agent.youtube = NexLevYouTube(_api({p: (429, {}) for p in ROUTES}), fallback=fakes["youtube"])
    agent.run_session(cid)
    assert fakes["youtube"].searches == []  # the budget would not cover it
    with session_factory()() as db:
        from app.models import ResearchSession
        assert db.scalars(select(ResearchSession).where(ResearchSession.campaign_id == cid)).all()[-1].status.value \
            == "completed"
