"""End-to-end workflow through the HTTP API, on real PostgreSQL, with fake external services."""

from sqlalchemy import func, select

from app.agent.scheduler import campaigns_due
from app.db import session_factory
from app.models import (
    AgentState,
    Campaign,
    CommentDraft,
    DiscoveredVideo,
    ResearchSession,
    VideoAnalysis,
)

SAMPLE_URL = "https://www.youtube.com/watch?v=SAMPLE00001"


def create(client, **kw):
    body = {"niche": "sourdough baking", "keywords": ["levain"], "sample_url": SAMPLE_URL, **kw}
    r = client.post("/api/campaigns", json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_create_campaign_analyses_sample(client, fakes):
    cid = create(client)
    data = client.get(f"/api/campaigns/{cid}").json()
    assert data["active_sample"]["status"] == "analysed"
    assert data["active_sample"]["title"] == "How to start sourdough baking at home"
    assert data["campaign"]["niche_profile"]["detected_niche"] == "Home sourdough baking"
    # Generated queries first, then the user's keywords
    assert data["campaign"]["search_queries"][:3] == ["sourdough starter tips", "sourdough shaping", "levain schedule"]
    assert "levain" in data["campaign"]["search_queries"]
    assert data["campaign"]["status"] == "idle"


def test_invalid_sample_url_rejected(client):
    r = client.post("/api/campaigns", json={"niche": "x y", "sample_url": "https://example.com/nothing"})
    assert r.status_code == 422


def test_full_session_discovers_watches_and_decides(client, fakes, dispatcher):
    cid = create(client)
    r = client.post(f"/api/campaigns/{cid}/start")
    assert r.status_code == 200
    assert dispatcher.sessions == [(cid, "manual")]

    sessions = client.get(f"/api/campaigns/{cid}/sessions").json()
    assert len(sessions) == 1
    s = sessions[0]
    assert s["status"] == "completed", s
    # 2 queries x 5 results
    assert s["videos_discovered"] == 10
    assert s["youtube_quota_units"] == 2 * 100 + 2 + 6  # searches, videos.list, comment reads
    assert len(fakes["youtube"].comment_reads) == 6
    assert s["videos_analysed"] == 6  # analyses_per_session default
    assert s["videos_watched"] == 6
    assert s["claude_input_tokens"] > 0

    # Off-topic results were skipped at triage, with an explanation
    skipped = client.get(f"/api/campaigns/{cid}/videos", params={"decision": "SKIP"}).json()
    triage_skips = [v for v in skipped if v["latest_analysis"]["stage"] == "triage"]
    assert triage_skips and all("gossip" in v["title"].lower() for v in triage_skips)
    assert all("Skipped at triage" in v["latest_analysis"]["explanation"] for v in triage_skips)

    # Full analyses: scores clamped, frames recorded, device used only for research actions
    with session_factory()() as db:
        full = db.scalars(select(VideoAnalysis).where(VideoAnalysis.stage == "full")).all()
        assert len(full) == 6
        assert all(a.relevance_score == 10 for a in full)
        assert all(a.watched_on_device and a.frames_analysed == 4 for a in full)
    assert all(n == 4 for _, n in fakes["brain"].evaluated)
    actions = {entry.split(" ")[0] for entry in fakes["device"].log}
    assert actions <= {"open", "screenshot", "stop", "connect", "tap", "swipe", "back"}
    taps = [e for e in fakes["device"].log if e.startswith("tap")]
    assert taps and all(t == "tap ...more" for t in taps)  # only navigation, never like/subscribe
    assert fakes["device"].log.count("stop") == 6

    data = client.get(f"/api/campaigns/{cid}").json()
    st = data["stats"]
    assert st["discovered"] == 10
    assert st["analysed"] == 6
    assert st["saved"] >= 1 and st["comment_draft"] >= 1
    assert st["drafts_pending"] == st["comment_draft"]
    assert data["today"]["analysed"] == 6 and data["today"]["watched"] == 6

    drafts = client.get(f"/api/campaigns/{cid}/drafts").json()
    assert drafts and drafts[0]["status"] == "pending"
    assert drafts[0]["video_url"].startswith("https://www.youtube.com/watch?v=")


def test_navigation_can_be_disabled(client, fakes, dispatcher):
    cid = create(client)
    r = client.put(f"/api/campaigns/{cid}/settings", json={"device_navigation_enabled": False})
    assert r.status_code == 200 and r.json()["device_navigation_enabled"] is False
    client.post(f"/api/campaigns/{cid}/start")
    actions = {entry.split(" ")[0] for entry in fakes["device"].log}
    assert actions <= {"open", "screenshot", "stop", "connect"}
    assert fakes["device"].log.count("stop") == 6


def test_in_app_search_ranks_results_and_full_video_watch(client, fakes, dispatcher):
    import dataclasses

    device = fakes["device"]
    device.app_results = lambda q: [f"{q} part 2", "Only in the app", f"{q} part 1"]
    yt = fakes["youtube"]
    yt.add("APPONLY0001", "Only in the app")
    yt.videos["APPONLY0001"] = dataclasses.replace(yt.videos["APPONLY0001"], channel_title="Baker")
    cid = create(client)
    r = client.put(f"/api/campaigns/{cid}/settings", json={
        "device_search_enabled": True, "watch_full_video": True, "analyses_per_session": 3,
        "device_read_transcript": False,
        "ad_skip_after_seconds": 5,
        "ads_watched_in_full_per_10": 3,
    })
    assert r.status_code == 200 and r.json()["device_search_enabled"] and r.json()["watch_full_video"]
    assert r.json()["ad_skip_after_seconds"] == 5 and r.json()["ads_watched_in_full_per_10"] == 3
    client.post(f"/api/campaigns/{cid}/start")

    typed = [e for e in device.log if e.startswith("type ")]
    # Two discovery searches, then each analysed video is opened from its search results
    assert typed[:2] == ["type sourdough starter tips", "type sourdough shaping"]
    assert len(typed) == 5
    # Only the search box and safe navigation were touched
    taps = {e for e in device.log if e.startswith("tap") and "play video" not in e}
    assert taps <= {"tap Search com.google.android.youtube:id/menu_item_1", "tap ...more"}

    videos = client.get(f"/api/campaigns/{cid}/videos").json()
    ranked = {v["title"]: v["app_search_rank"] for v in videos if v["app_search_rank"]}
    assert ranked == {
        "sourdough starter tips part 2": 1, "sourdough starter tips part 1": 3,
        "sourdough shaping part 2": 1, "sourdough shaping part 1": 3,
        "Only in the app": 2,
    }
    # The app-only video was identified by its exact title once, then reused
    app_only = next(v for v in videos if v["title"] == "Only in the app")
    assert app_only["discovered_via"] == "app" and app_only["youtube_video_id"] == "APPONLY0001"
    assert yt.searches.count(("Only in the app", "relevance")) == 1
    events = client.get(f"/api/campaigns/{cid}/activity").json()
    lookups = [e for e in events if e["event"] == "app_lookup"]
    assert len(lookups) == 1 and lookups[0]["data"]["outcome"] == "added"

    # App order first: the two #1 results, then the #2 (app-only) video
    assert [vid for vid, _ in fakes["brain"].evaluated][2] == "APPONLY0001"

    # Full-video watching: 600 s videos are watched to 5 s before the end
    watched = [e for e in events if e["event"] == "watched"]
    assert len(watched) == 3 and all("~595s" in e["message"] for e in watched)
    assert all("opened from in-app search" in e["message"] for e in watched)
    # The phone tapped the chosen result cards, not engagement controls
    assert sum(1 for e in device.log if e.startswith("tap ") and "play video" in e) == 3


def test_app_only_lookups_respect_daily_cap(client, fakes, dispatcher):
    fakes["device"].app_results = lambda q: ["Seen only in the app A", "Seen only in the app B"]
    cid = create(client)
    client.put(f"/api/campaigns/{cid}/settings", json={"device_search_enabled": True, "daily_app_lookup_limit": 1})
    client.post(f"/api/campaigns/{cid}/start")
    events = client.get(f"/api/campaigns/{cid}/activity").json()
    assert len([e for e in events if e["event"] == "app_lookup"]) == 1
    app_events = [e for e in events if e["event"] == "app_search"]
    skipped = [t for e in app_events for t in e["data"]["not_looked_up"]]
    assert "Seen only in the app B" in skipped


def test_full_video_watch_respects_session_time_budget(client, fakes, dispatcher, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "session_stale_after_minutes", 30)  # 10-minute watch budget
    cid = create(client)
    client.put(f"/api/campaigns/{cid}/settings", json={"watch_full_video": True, "analyses_per_session": 3})
    client.post(f"/api/campaigns/{cid}/start")
    s = client.get(f"/api/campaigns/{cid}/sessions").json()[0]
    assert s["status"] == "completed"
    assert s["videos_analysed"] == 3 and s["videos_watched"] == 1  # one 600 s video fits, then metadata only


def test_watching_stops_at_the_session_deadline_not_only_the_watch_budget(client, fakes, dispatcher, clock,
                                                                         monkeypatch):
    """Ads, navigation and analysis take wall-clock time on top of watching: a
    run that only counted watching outlived the stale timeout, lost its phone
    lock and overlapped the next run on the same phone."""
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "session_stale_after_minutes", 60)  # 40 minutes of watching
    brain = fakes["brain"]
    evaluate = brain.evaluate

    def slow_evaluate(*args, **kwargs):
        clock.advance(minutes=35)  # time spent outside the watch window
        return evaluate(*args, **kwargs)

    monkeypatch.setattr(brain, "evaluate", slow_evaluate)
    cid = create(client)
    client.put(f"/api/campaigns/{cid}/settings", json={"watch_full_video": True, "analyses_per_session": 3})
    client.post(f"/api/campaigns/{cid}/start")
    s = client.get(f"/api/campaigns/{cid}/sessions").json()[0]
    assert s["status"] == "completed"
    # Three 600 s videos fit the 40-minute budget, but after the first one the
    # deadline leaves under 10 minutes: the rest are analysed without watching.
    assert s["videos_analysed"] == 3 and s["videos_watched"] == 1


def test_second_session_avoids_duplicates_and_rotates_queries(client, fakes, agent, clock):
    cid = create(client)
    client.post(f"/api/campaigns/{cid}/start")
    first_queries = [q for q, _ in fakes["youtube"].searches]
    clock.advance(minutes=61)
    agent.run_session(cid)
    clock.advance(minutes=61)
    agent.run_session(cid)
    queries = [q for q, _ in fakes["youtube"].searches]
    assert queries[:2] == first_queries
    assert queries[2] != queries[0]  # rotation moves on to the next query
    with session_factory()() as db:
        total = db.scalar(select(func.count(DiscoveredVideo.id)))
        distinct = db.scalar(select(func.count(func.distinct(DiscoveredVideo.youtube_video_id))))
        assert total == distinct
        # Each video is evaluated at most once
        per_video = db.execute(
            select(VideoAnalysis.video_id, func.count()).group_by(VideoAnalysis.video_id)
        ).all()
        assert all(n == 1 for _, n in per_video)
    evaluated = [v for v, _ in fakes["brain"].evaluated]
    assert len(evaluated) == len(set(evaluated))


def test_repeated_query_returns_no_new_videos(client, fakes, agent, clock):
    cid = create(client)
    with session_factory()() as db:
        c = db.get(Campaign, cid)
        c.search_queries = ["only one query"]
        db.commit()
    client.post(f"/api/campaigns/{cid}/start")
    clock.advance(minutes=61)
    agent.run_session(cid)
    with session_factory()() as db:
        sessions = db.scalars(select(ResearchSession).order_by(ResearchSession.id)).all()
        assert sessions[0].videos_discovered == 5
        assert sessions[1].videos_discovered == 0


def test_pause_resume_stop_transitions(client, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = create(client)
    assert client.post(f"/api/campaigns/{cid}/pause").status_code == 409
    assert client.post(f"/api/campaigns/{cid}/start").json()["status"] == "running"
    assert client.post(f"/api/campaigns/{cid}/pause").json()["status"] == "paused"
    assert client.post(f"/api/campaigns/{cid}/resume").json()["status"] == "running"
    assert client.post(f"/api/campaigns/{cid}/stop").json()["status"] == "stopped"
    assert client.post(f"/api/campaigns/{cid}/resume").status_code == 409
    assert client.post(f"/api/campaigns/{cid}/start").json()["status"] == "running"
    log = client.get(f"/api/campaigns/{cid}/activity").json()
    events = [e["event"] for e in log]
    assert {"agent_start", "agent_pause", "agent_resume", "agent_stop"} <= set(events)


def test_paused_campaign_aborts_session_midway(client, fakes, agent, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = create(client)
    client.post(f"/api/campaigns/{cid}/start")

    original = fakes["brain"].evaluate

    def evaluate_then_pause(*a, **kw):
        result = original(*a, **kw)
        with session_factory()() as db:
            c = db.get(Campaign, cid)
            from app.models import CampaignStatus

            c.status = CampaignStatus.PAUSED
            db.commit()
        return result

    fakes["brain"].evaluate = evaluate_then_pause
    sid = agent.run_session(cid)
    with session_factory()() as db:
        s = db.get(ResearchSession, sid)
        assert s.status.value == "aborted"
        assert s.videos_analysed == 1


def test_starting_a_campaign_leaves_the_others_running(client, dispatcher):
    """Each run claims its own phone; MAX_PARALLEL_RUNS limits how many run at once."""
    dispatcher.run_sessions_inline = False
    a = create(client)
    b = create(client, niche="cast iron cooking")
    client.post(f"/api/campaigns/{a}/start")
    client.post(f"/api/campaigns/{b}/start")
    assert client.get(f"/api/campaigns/{a}").json()["campaign"]["status"] == "running"
    assert client.get(f"/api/campaigns/{b}").json()["campaign"]["status"] == "running"
    client.post(f"/api/campaigns/{a}/pause")
    assert client.post(f"/api/campaigns/{a}/resume").status_code == 200


def test_scheduler_respects_interval_hours_and_daily_limits(client, agent, clock, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = create(client)
    client.post(f"/api/campaigns/{cid}/start")
    with session_factory()() as db:
        assert campaigns_due(db, clock()) == [cid]
        db.commit()
    agent.run_session(cid)
    with session_factory()() as db:
        assert campaigns_due(db, clock()) == []  # interval not elapsed
        db.commit()
        assert db.get(Campaign, cid).agent_state == AgentState.WAITING

    clock.advance(minutes=61)
    with session_factory()() as db:
        assert campaigns_due(db, clock()) == [cid]
        db.commit()

    # Outside operating hours (23:00 UTC)
    clock.t = clock.t.replace(hour=23)
    with session_factory()() as db:
        assert campaigns_due(db, clock()) == []
        db.commit()
        assert db.get(Campaign, cid).agent_state == AgentState.OUTSIDE_HOURS

    # Daily limit: with analysis limit 6, the one session already used it up
    clock.t = clock.t.replace(hour=12)
    client.put(f"/api/campaigns/{cid}/settings", json={"daily_analysis_limit": 6})
    with session_factory()() as db:
        assert campaigns_due(db, clock()) == []
        db.commit()
        c = db.get(Campaign, cid)
        assert c.agent_state == AgentState.DAILY_LIMIT
        assert "analysis limit" in c.agent_state_detail

    # Next day the limits reset and the agent resumes on schedule
    clock.advance(days=1)
    clock.t = clock.t.replace(hour=9)
    with session_factory()() as db:
        assert campaigns_due(db, clock()) == [cid]
        db.commit()


def test_claude_outage_fails_session_and_schedules_retry(client, fakes, agent, clock, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = create(client)
    client.post(f"/api/campaigns/{cid}/start")
    fakes["brain"].unavailable = True
    sid = agent.run_session(cid)
    with session_factory()() as db:
        s = db.get(ResearchSession, sid)
        assert s.status.value == "failed" and "simulated outage" in s.error
        c = db.get(Campaign, cid)
        assert c.agent_state == AgentState.ERROR
    # Retries after ~5 minutes rather than the full interval
    fakes["brain"].unavailable = False
    clock.advance(minutes=4)
    with session_factory()() as db:
        assert campaigns_due(db, clock()) == []
        db.commit()
    clock.advance(minutes=2)
    with session_factory()() as db:
        assert campaigns_due(db, clock()) == [cid]
        db.commit()
    agent.run_session(cid)
    with session_factory()() as db:
        assert db.get(Campaign, cid).agent_state == AgentState.WAITING


def test_device_failure_falls_back_to_metadata_analysis(client, fakes, agent, dispatcher):
    dispatcher.run_sessions_inline = False
    fakes["device"].fail_open = True
    cid = create(client)
    client.post(f"/api/campaigns/{cid}/start")
    sid = agent.run_session(cid)
    with session_factory()() as db:
        s = db.get(ResearchSession, sid)
        assert s.status.value == "completed"
        assert s.videos_analysed == 6 and s.videos_watched == 0
    device = client.get("/api/device").json()
    assert device["status"] == "error"
    assert "simulated playback failure" in device["last_error"]


def test_watch_disabled_and_drafts_disabled(client, fakes, agent, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = create(client)
    client.put(f"/api/campaigns/{cid}/settings",
               json={"watch_enabled": False, "comment_drafts_enabled": False})
    client.post(f"/api/campaigns/{cid}/start")
    agent.run_session(cid)
    assert fakes["device"].log == []
    with session_factory()() as db:
        assert db.scalar(select(func.count(CommentDraft.id))) == 0


def test_youtube_quota_exhausted_still_analyses_backlog(client, fakes, agent, clock, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = create(client)
    client.put(f"/api/campaigns/{cid}/settings", json={"analyses_per_session": 2})
    client.post(f"/api/campaigns/{cid}/start")
    agent.run_session(cid)
    fakes["youtube"].quota_exceeded = True
    clock.advance(minutes=61)
    sid = agent.run_session(cid)
    with session_factory()() as db:
        s = db.get(ResearchSession, sid)
        assert s.status.value == "completed"
        assert s.videos_discovered == 0 and s.videos_analysed == 2


def test_change_niche_regenerates_queries(client, fakes):
    cid = create(client)
    r = client.patch(f"/api/campaigns/{cid}", json={"niche": "gluten-free baking", "keywords": ["rice flour"]})
    assert r.status_code == 200
    c = client.get(f"/api/campaigns/{cid}").json()["campaign"]
    assert c["niche"] == "gluten-free baking"
    assert "rice flour" in c["search_queries"]


def test_submit_another_sample(client, fakes):
    cid = create(client)
    fakes["youtube"].add("SECOND00002", "Shaping a batard step by step")
    r = client.post(f"/api/campaigns/{cid}/samples", json={"url": "https://youtu.be/SECOND00002"})
    assert r.status_code == 201
    assert r.json()["status"] in ("pending", "analysed")
    data = client.get(f"/api/campaigns/{cid}").json()
    assert data["active_sample"]["youtube_video_id"] == "SECOND00002"
    assert data["active_sample"]["status"] == "analysed"
    assert len(client.get(f"/api/campaigns/{cid}/samples").json()) == 2


def test_comment_draft_review(client):
    cid = create(client)
    client.post(f"/api/campaigns/{cid}/start")
    drafts = client.get(f"/api/campaigns/{cid}/drafts").json()
    d = drafts[0]
    r = client.patch(f"/api/drafts/{d['id']}", json={"text": "Edited by a human"})
    assert r.json()["text"] == "Edited by a human" and r.json()["status"] == "pending"
    r = client.post(f"/api/drafts/{d['id']}/approve", json={"note": "will post myself"})
    assert r.json()["status"] == "approved" and r.json()["reviewed_at"]
    assert client.get(f"/api/campaigns/{cid}/drafts").json() == drafts[1:]
    approved = client.get(f"/api/campaigns/{cid}/drafts", params={"status": "approved"}).json()
    assert [x["id"] for x in approved] == [d["id"]]
    assert client.patch(f"/api/drafts/{d['id']}", json={"text": "   "}).status_code == 422


def test_daily_report_and_history(client):
    cid = create(client)
    client.post(f"/api/campaigns/{cid}/start")
    reports = client.get(f"/api/campaigns/{cid}/reports/daily", params={"days": 3}).json()
    assert len(reports) == 3
    today = reports[0]
    assert today["date"] == "2026-12-02"
    assert today["sessions"] == 1 and today["discovered"] == 10
    assert today["analysed"] == 6 and today["watched"] == 6
    assert today["youtube_quota_units"] == 208
    assert reports[1]["sessions"] == 0
    video = client.get(f"/api/videos/{today['top_saved'][0]['id']}").json() if today["top_saved"] else None
    if video:
        assert video["analyses"][0]["decision"] == "SAVE"


def test_status_endpoint_reports_safety(client):
    s = client.get("/api/status").json()
    assert s["safety"]["auto_engagement"] is False
    assert s["integrations"]["device_configured"] is True


def test_api_token_required_when_configured(client, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "api_auth_token", "secret")
    assert client.get("/api/campaigns").status_code == 401
    assert client.get("/api/campaigns", headers={"Authorization": "Bearer secret"}).status_code == 200
    assert client.get("/healthz").status_code == 200


def test_phone_screen_panel_serves_latest_screenshot(client):
    import io

    from PIL import Image

    from app.services import live_screen
    from app.services.live_screen import PublishingDevice

    live_screen._redis().delete(live_screen.IMAGE_KEY, live_screen.META_KEY)
    assert client.get("/api/device/screen").status_code == 204
    assert client.get("/api/device/screen/info").json() is None

    buf = io.BytesIO()
    Image.new("RGB", (1080, 2400), "red").save(buf, format="PNG")

    class Dev:
        def screenshot(self):
            return buf.getvalue()

        def press_back(self):
            return "back"

    dev = PublishingDevice(Dev())
    assert dev.screenshot() == buf.getvalue()
    assert dev.press_back() == "back"

    info = client.get("/api/device/screen/info").json()
    assert info["transport"] == "ADB" and info["captured_at"]
    resp = client.get("/api/device/screen")
    assert resp.status_code == 200 and resp.headers["content-type"] == "image/jpeg"
    assert max(Image.open(io.BytesIO(resp.content)).size) == 720
    live_screen._redis().delete(live_screen.IMAGE_KEY, live_screen.META_KEY)


def test_run_progress_queued_running_finished(client, fakes):
    from app.services import progress

    cid = create(client)
    progress._redis().delete(progress._key(cid))
    assert client.get(f"/api/campaigns/{cid}/progress").json() is None
    client.post(f"/api/campaigns/{cid}/start")
    assert client.post(f"/api/campaigns/{cid}/run-now").status_code == 202
    p = client.get(f"/api/campaigns/{cid}/progress").json()
    assert p["state"] in ("queued", "running")  # the test dispatcher may run inline

    progress.set_state(cid, "running", "Run started")
    from app.agent import activity
    from app.db import session_scope

    with session_scope() as db:
        activity.record(db, "search", "Searched 'x' in the YouTube app", campaign_id=cid)
    p = client.get(f"/api/campaigns/{cid}/progress").json()
    assert p["state"] == "running" and "YouTube app" in p["message"]

    progress.finish(cid)
    p = client.get(f"/api/campaigns/{cid}/progress").json()
    assert p["state"] == "finished" and "YouTube app" in p["message"]
    with session_scope() as db:  # activity after the run does not reopen it
        activity.record(db, "agent_state", "later", campaign_id=cid)
    assert client.get(f"/api/campaigns/{cid}/progress").json()["state"] == "finished"
    progress._redis().delete(progress._key(cid))


def test_worker_restart_releases_an_interrupted_run(client, monkeypatch):
    from app import worker
    from app.models import SessionStatus

    cid = create(client)
    with session_factory()() as db:
        db.add(ResearchSession(campaign_id=cid, trigger="manual", status=SessionStatus.RUNNING))
        db.commit()
    lock = worker.phones.PHONE_LOCK.format("phone-2")
    worker._redis().set(lock, "held-by-a-killed-run")
    stopped = []

    class FakePhone:
        def status(self):
            return "running"

        def stop(self):
            stopped.append(True)

    class FakePower:
        phone = FakePhone()

    asked = []
    monkeypatch.setattr(worker.runtime, "build_phone_power", lambda pid=None: asked.append(pid) or FakePower())

    assert worker.recover_interrupted_runs() == 1
    assert not worker._redis().exists(lock)
    assert asked == ["phone-2"] and stopped == [True]  # only the phone the cut-off run held
    with session_factory()() as db:
        s = db.scalars(select(ResearchSession)).one()
        assert s.status == SessionStatus.ABORTED and "restarted" in s.error


def test_a_run_redelivered_after_a_restart_is_not_replayed(client, monkeypatch):
    from app import worker

    cid = create(client)
    started = []
    monkeypatch.setattr(worker, "_phone_for_run", lambda c, p=None: started.append(c))

    worker.run_research_session.push_request(delivery_info={"redelivered": True})
    try:
        assert worker.run_research_session.run(cid, "manual") is None
    finally:
        worker.run_research_session.pop_request()
    assert started == []


def test_scheduler_queues_at_most_one_run_and_none_during_a_run(client, monkeypatch):
    from app import worker

    cid = create(client)
    r = worker._redis()
    lock = worker.phones.PHONE_LOCK.format("phone-1")
    r.delete(lock, worker.QUEUED_KEY.format(cid))
    queued = []
    monkeypatch.setattr(worker, "campaigns_due", lambda db, now, max_parallel=1: [cid])
    monkeypatch.setattr(worker.run_research_session, "delay", lambda *a: queued.append(a))

    assert worker.scheduler_tick.run() == [cid]
    assert worker.scheduler_tick.run() == []  # already queued
    assert queued == [(cid, "schedule")]

    r.delete(worker.QUEUED_KEY.format(cid))
    r.set(lock, "busy")
    try:
        assert worker.scheduler_tick.run() == []  # a run is in progress
    finally:
        r.delete(lock)
    assert len(queued) == 1


def test_a_scheduled_run_that_is_no_longer_due_does_nothing(client, monkeypatch):
    from app import worker

    cid = create(client)
    started = []
    monkeypatch.setattr(worker, "_still_due", lambda c: False)
    monkeypatch.setattr(worker, "_phone_for_run", lambda c, p=None: started.append(c))
    worker._redis().set(worker.QUEUED_KEY.format(cid), "1")
    assert worker.run_research_session.run(cid, "schedule") is None
    assert started == [] and not worker._redis().exists(worker.QUEUED_KEY.format(cid))
    with session_factory()() as db:
        assert db.scalar(select(func.count(ResearchSession.id))) == 0
