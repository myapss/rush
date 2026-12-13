"""Campaign filters: skip Shorts and non-English videos."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.agent.filters import is_english, is_short
from app.db import session_factory
from app.models import DiscoveredVideo, VideoStatus
from tests.test_suggestions import GRAPH, SuggestDevice, quota_used_campaign, suggested_rows


@pytest.mark.parametrize("title,duration,tags,expected", [
    ("He Changed His Route Just To See Her | The Cleaner's Daughter Part 2 #shorts", None, [], True),
    ("Poor girl at school", 43, [], True),
    ("Poor girl at school", 180, [], True),
    ("Poor girl at school", 181, [], False),
    ("Poor girl at school", 1200, ["shorts"], True),
    ("Rich Girl Stole the Poor Girl's Scholarship Essay", 1500, ["drama"], False),
])
def test_shorts(title, duration, tags, expected):
    assert is_short(title, "", tags, duration) is expected


@pytest.mark.parametrize("title,language,expected", [
    ("فتاة فقيرة في مدرسة غنية: سري!", None, False),  # seen on Campaign 4
    ("가난한 소녀와 부자 학교", None, False),
    ("La chica pobre que todos humillaron en la escuela de los ricos", None, False),
    ("Ela foi humilhada na escola, mas ninguém sabia que ela era rica", None, False),
    ("They Humiliated the Janitor's Daughter… Until a Billionaire Walked In | Full Movie", None, True),
    ("THE BICYCLEBOY", None, True),
    ("Jise Sab Kamzor Samajhte Thay | Korean School Drama | Episode 1", None, False),
    ("Di Balik Julukan Bloody Mary, Kelakuannya Penuh Plot Twist!", None, False),
    ("Golden School (Episode 1)", None, True),
    ("He Wore The Same Shirt Every Day… Then The Whole Class Did THIS 😭💛", None, True),
    ("Any title", "en-US", True),
    ("School ki Sab Se Ghareeb Ladki Aur Ameer Ladka, Nafrat Se Shuru Hui", "en", False),  # labelled English
    ("The Rich Kid Who Called Me Laundromat Boy", "en", True),
    ("Any title", "hi", False),
])
def test_english(title, language, expected):
    assert is_english(title, None, language) is expected


def _row(cid, vid, title, duration, language=None):
    return DiscoveredVideo(
        campaign_id=cid, youtube_video_id=vid, url=f"https://www.youtube.com/watch?v={vid}", title=title,
        description="", tags=[], duration_seconds=duration, language=language, search_query="q",
        discovered_via="api", discovered_at=datetime.now(timezone.utc), status=VideoStatus.DISCOVERED,
    )


def test_filtered_videos_are_skipped_before_claude_or_the_phone(client, agent, fakes, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client, skip_shorts=True, english_only=True)
    with session_factory()() as db:
        db.add_all([
            _row(cid, "SHORT000001", "Sourdough in 30 seconds #shorts", 30),
            _row(cid, "ARABIC00001", "خبز العجين المخمر في المنزل", 900),
            _row(cid, "HINDI000001", "Sourdough starter guide", 900, language="hi"),
            _row(cid, "KEEP0000001", "How to feed a sourdough starter", 900, language="en"),
        ])
        db.commit()
    agent.run_session(cid)
    with session_factory()() as db:
        rows = {v.youtube_video_id: v for v in db.scalars(select(DiscoveredVideo).where(DiscoveredVideo.campaign_id == cid))}
    for vid in ("SHORT000001", "ARABIC00001", "HINDI000001"):
        assert rows[vid].status == VideoStatus.SKIPPED, vid
        assert "campaign's filters" in rows[vid].triage_reason
    assert "filters" not in (rows["KEEP0000001"].triage_reason or "")


def test_filters_are_off_by_default(client):
    cid = quota_used_campaign(client)
    s = client.get(f"/api/campaigns/{cid}/settings").json()
    assert s["skip_shorts"] is False and s["english_only"] is False
    s = client.put(f"/api/campaigns/{cid}/settings", json={"skip_shorts": True}).json()
    assert s["skip_shorts"] is True and s["english_only"] is False


def test_suggestions_skip_shorts_and_non_english(client, agent, fakes, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client, suggestions_when_quota_out=True, skip_shorts=True, english_only=True)
    graph = {
        "seed": ["Pan de masa madre para los principiantes en casa", "Sourdough starter day 1",
                 "Sourdough tip #shorts"],
        "Sourdough starter day 1": [],
    }
    agent.device = SuggestDevice(graph)
    agent.run_session(cid)
    assert [r.title for r in suggested_rows(cid)] == ["Sourdough starter day 1"]
