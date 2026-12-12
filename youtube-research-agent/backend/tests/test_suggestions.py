"""Suggestions mode: with the YouTube quota budget used up, the phone keeps
researching by following the videos YouTube suggests under a video."""

from types import SimpleNamespace

from sqlalchemy import select

from app.agent.research import is_suggested_id
from app.agent.schedule import can_follow_suggestions
from app.db import session_factory
from app.models import ActivityLog, DiscoveredVideo
from app.services.navigator import WatchResult, parse_card, read_suggestions
from app.services.ui import parse_ui_dump
from tests.fakes import FakeDevice, node, screen
from tests.test_workflow import create


def card_desc(title: str, channel: str = "Baker", views: str = "12K views",
              length: str = "10 minutes, 2 seconds") -> str:
    return f"{title} - {length} - Go to channel {channel} - {views} - 2 weeks ago - play video"


class SuggestDevice(FakeDevice):
    """A watch page per video: the player on top and that video's suggestions
    under it. Tapping a suggestion opens its page."""

    def __init__(self, graph: dict[str, list[str]], lengths: dict[str, str] | None = None) -> None:
        super().__init__()
        self.graph = graph
        self.lengths = lengths or {}
        self.on = "seed"

    def _page(self) -> str:
        return screen(
            node(desc="Video player", clickable=True, bounds=(0, 0, 1080, 600)),
            *[node(desc=card_desc(t, length=self.lengths.get(t, "10 minutes, 2 seconds")), clickable=True,
                   bounds=(0, 700 + i * 300, 1080, 980 + i * 300))
              for i, t in enumerate(self.graph.get(self.on, []))],
        )

    def open_video(self, url: str) -> None:
        self.log.append(f"open {url}")
        # Pages keyed "id:<video id>" open for that video; anything else is "seed".
        self.on = next((k for k in self.graph if k.startswith("id:") and k[3:] in url), "seed")

    def ui_elements(self):
        if self.screens:
            self._current = self.screens.pop(0)
        else:
            self._current = self._page()
        return parse_ui_dump(self._current)

    def tap(self, x: int, y: int):
        target = super().tap(x, y)
        card = parse_card(target.desc)
        if card is not None:
            self.on = card.title
        return target


GRAPH = {
    "seed": ["Sourdough starter day 1", "Celebrity gossip roundup", "How to start sourdough baking at home"],
    "Sourdough starter day 1": ["Shaping a batard", "Sourdough starter day 1"],
    "Shaping a batard": ["Celebrity gossip again"],
}


def quota_used_campaign(client, **settings):
    cid = create(client)
    client.put(f"/api/campaigns/{cid}/settings", json={
        "daily_youtube_quota_units": 50,  # below one search: discovery is skipped
        "analyses_per_session": 5,
        **settings,
    })
    client.post(f"/api/campaigns/{cid}/start")
    return cid


def suggested_rows(cid):
    with session_factory()() as db:
        return db.scalars(select(DiscoveredVideo).where(
            DiscoveredVideo.campaign_id == cid, DiscoveredVideo.discovered_via == "suggested")
            .order_by(DiscoveredVideo.id)).all()


def test_suggestions_mode_follows_relevant_suggestions_without_quota(client, agent, fakes, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client, suggestions_when_quota_out=True)
    device = SuggestDevice(GRAPH)
    agent.device = device
    units_before = fakes["youtube"].units_used

    agent.run_session(cid)

    rows = suggested_rows(cid)
    # Started under the sample, went to "starter day 1", then "batard"; gossip and
    # videos already known (the sample) were never opened.
    assert [r.title for r in rows] == ["Sourdough starter day 1", "Shaping a batard"]
    assert all(is_suggested_id(r.youtube_video_id) for r in rows)
    assert rows[1].search_query == "suggested under 'Sourdough starter day 1'"
    assert all(r.status.value in ("analysed", "skipped") for r in rows)
    assert all(r.view_count == 12_000 and r.duration_seconds == 602 for r in rows)
    # Claude saw the frames of both videos; no comment draft without a real id.
    assert [frames for _, frames in fakes["brain"].evaluated] == [4, 4]
    assert fakes["youtube"].units_used == units_before  # no quota used
    taps = [entry for entry in device.log if entry.startswith("tap")]
    assert len(taps) == 2 and "gossip" not in " ".join(taps).lower()
    assert "pause" in device.log and device.log[-1] == "stop"
    with session_factory()() as db:
        notes = [a.message for a in db.scalars(select(ActivityLog).where(ActivityLog.event == "suggestions"))]
    assert any("quota budget used up" in n for n in notes)
    assert any("relevant enough" in n for n in notes), notes  # stopped at the gossip-only page


def test_suggestions_mode_is_off_by_default(client, agent, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client)
    device = SuggestDevice(GRAPH)
    agent.device = device
    agent.run_session(cid)
    assert suggested_rows(cid) == []
    assert not any(entry.startswith("open") for entry in device.log)


def test_suggestions_stop_at_the_session_analysis_cap(client, agent, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client, suggestions_when_quota_out=True, analyses_per_session=1)
    agent.device = SuggestDevice(GRAPH)
    agent.run_session(cid)
    assert [r.title for r in suggested_rows(cid)] == ["Sourdough starter day 1"]


def test_suggested_videos_are_identified_once_quota_is_back(client, agent, fakes, clock, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client, suggestions_when_quota_out=True)
    agent.device = SuggestDevice(GRAPH)
    agent.run_session(cid)

    fakes["youtube"].add("REALSTARTER", "Sourdough starter day 1")
    fakes["youtube"].videos["REALSTARTER"].channel_title = "Baker"
    client.put(f"/api/campaigns/{cid}/settings", json={"daily_youtube_quota_units": 3000})
    clock.advance(days=1)
    agent.run_session(cid)

    rows = {r.title: r for r in suggested_rows(cid)}
    assert rows["Sourdough starter day 1"].youtube_video_id == "REALSTARTER"
    assert rows["Sourdough starter day 1"].like_count == 50  # exact stats from the API now
    assert rows["Shaping a batard"].error and is_suggested_id(rows["Shaping a batard"].youtube_video_id)


def test_campaign_stays_active_when_quota_is_used_up_in_suggestions_mode():
    usage = SimpleNamespace(discovered=10, watched=3, youtube_units=3000)
    on = SimpleNamespace(suggestions_when_quota_out=True, watch_enabled=True, daily_discovery_limit=150,
                         daily_watch_limit=15)
    assert can_follow_suggestions(usage, on)
    assert not can_follow_suggestions(usage, SimpleNamespace(**{**vars(on), "suggestions_when_quota_out": False}))
    assert not can_follow_suggestions(SimpleNamespace(**{**vars(usage), "watched": 15}), on)


def test_read_suggestions_ignores_the_player_and_scrolls_back():
    device = SuggestDevice(GRAPH)
    cards = read_suggestions(device, WatchResult(), sleep=lambda s: None)
    assert [c.title for c in cards] == GRAPH["seed"]
    swipes = device.log.count("swipe")
    assert swipes % 2 == 0  # every scroll down is scrolled back up


def test_parse_card_reads_length_views_and_age():
    card = parse_card("Big bake - 1 hour, 2 minutes, 3 seconds - Go to channel Baker - 2.1M views - 3 years ago"
                      " - play video")
    assert (card.title, card.channel, card.duration_seconds, card.views, card.age) == (
        "Big bake", "Baker", 3723, 2_100_000, "3 years ago")
    assert parse_card("Live now - Go to channel Baker - 1.2K watching - play video") is None  # live: no length


def test_suggested_ids_are_told_apart_from_youtube_ids():
    from app.agent.research import suggested_id

    vid = suggested_id("Sourdough starter day 1", "Baker")
    assert is_suggested_id(vid) and len(vid) <= 32
    assert vid == suggested_id("sourdough  STARTER day 1!", "baker")  # same video, same id
    assert not is_suggested_id("UF8uR6Z6KLc")


def test_parse_card_real_phone_descs():
    """Card texts as the YouTube app on a real phone shows them."""
    card = parse_card("Steve Jobs - 2005 Stanford Commencement Address - 14 minutes, 46 seconds - "
                      "Go to channel Steve Jobs Archive - Steve Jobs Archive - 2.1M views - 1 year ago - play video")
    assert card.title == "Steve Jobs - 2005 Stanford Commencement Address"
    assert card.channel == "Steve Jobs Archive"
    assert card.duration_seconds == 886
    assert card.age == "1 year ago"
    card = parse_card("Steve Jobs' 2005 Stanford Commencement Address - 15 minutes, 5 seconds - Go to channel "
                      "Stanford - Stanford - 49 million views - 18 years ago - play video")
    assert card.views == 49_000_000
    card = parse_card("Billionaire's Daughter PRETENDS To Be Poor || FULL HD MOVIE - 2 hours, 16 minutes, 56 seconds"
                      " - Go to channel De Royalz Klan Tales - De Royalz Klan Tales - 1.4 thousand views - 5 hours ago"
                      " - play video")
    assert card.views == 1_400
    assert card.duration_seconds == 2 * 3600 + 16 * 60 + 56
    assert card.age == "5 hours ago"


def ad_screen(seconds_left: int) -> str:
    """The watch page during an unskippable ad: its details panel covers the suggestions."""
    return screen(
        node(desc="Video player", clickable=True, bounds=(0, 0, 1080, 600)),
        node(desc="Sponsored My Ad Centre", bounds=(30, 480, 260, 590)),
        node(desc=f"0 minutes {18 - seconds_left} seconds of 0 minutes 18 seconds", bounds=(0, 560, 1080, 650)),
        node(desc="Install", clickable=True, bounds=(550, 700, 1030, 1600)),
        node(desc="Close ad panel", clickable=True, bounds=(970, 650, 1040, 700)),
    )


class AdThenSuggestDevice(SuggestDevice):
    """The starting video opens with an ad that only moves on while playing:
    pausing during it freezes the ad (and its panel) on screen."""

    def __init__(self, graph, ad_reads: int) -> None:
        super().__init__(graph)
        self.ad_reads = ad_reads
        self.paused = False

    def ui_elements(self):
        if self.ad_reads > 0:
            if not self.paused:
                self.ad_reads -= 1
            return parse_ui_dump(ad_screen(5 * self.ad_reads))
        return super().ui_elements()

    def pause_playback(self) -> None:
        super().pause_playback()
        self.paused = self.ad_reads > 0


def test_suggestions_wait_for_the_ad_before_pausing_and_reading(client, agent, fakes, dispatcher):
    """Seen on a real phone: an ad on the starting video was paused, its panel hid
    the suggestions, and the run found nothing to follow."""
    dispatcher.run_sessions_inline = False
    # An ad the settings say to watch in full: the old code paused it straight away.
    cid = quota_used_campaign(client, suggestions_when_quota_out=True, ads_watched_in_full_per_10=10)
    device = AdThenSuggestDevice(GRAPH, ad_reads=3)
    agent.device = device
    agent.run_session(cid)
    assert [r.title for r in suggested_rows(cid)] == ["Sourdough starter day 1", "Shaping a batard"]
    assert device.ad_reads == 0 and "pause" in device.log


import pytest  # noqa: E402


@pytest.mark.parametrize("under_saved", [["Saved bake"], ["Celebrity gossip roundup"]],
                         ids=["nothing-new", "nothing-relevant"])
def test_next_start_is_used_when_the_first_has_nothing_to_follow(client, agent, fakes, dispatcher, under_saved):
    """Seen on a real phone: every run started under the same saved video, whose
    suggestions had all been seen already (or were off-niche), so runs found nothing."""
    from datetime import datetime, timezone

    from app.models import Decision, VideoStatus

    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client, suggestions_when_quota_out=True)
    with session_factory()() as db:
        db.add(DiscoveredVideo(campaign_id=cid, youtube_video_id="savedVid001", url="u", title="Saved bake",
                               status=VideoStatus.ANALYSED, decision=Decision.SAVE,
                               processed_at=datetime.now(timezone.utc)))
        db.commit()
    device = SuggestDevice({**GRAPH, "id:savedVid001": under_saved})
    agent.device = device
    agent.run_session(cid)
    opened = [e for e in device.log if e.startswith("open")]
    assert "savedVid001" in opened[0] and "savedVid001" not in opened[1]
    assert [r.title for r in suggested_rows(cid)] == ["Sourdough starter day 1", "Shaping a batard"]
    with session_factory()() as db:
        notes = [a.message for a in db.scalars(select(ActivityLog).where(ActivityLog.event == "suggestions"))]
    assert any("starting again under" in n for n in notes), notes


def player_and_card(top: int, title: str = "Shaping a batard") -> str:
    return screen(
        node(desc="Video player", clickable=True, bounds=(0, 0, 1080, 600)),
        node(desc=card_desc(title), clickable=True, bounds=(0, top, 1080, top + 240)),
        node(desc="Home", bounds=(0, 2340, 1080, 2400)),
    )


def test_a_card_at_the_bottom_edge_is_scrolled_up_before_the_tap():
    """Seen on a real phone: a tap on a card's sliver at the bottom edge hit the
    navigation bar and left YouTube."""
    from app.services.navigator import tap_suggestion

    dev = FakeDevice()
    dev.screens = [player_and_card(2200), player_and_card(1200), player_and_card(700, "Other")]
    assert tap_suggestion(dev, "Shaping a batard", WatchResult(), sleep=lambda s: None)
    actions = [e for e in dev.log if e == "swipe" or e.startswith("tap")]
    assert actions[0] == "swipe" and actions[1].startswith("tap") and "batard" in actions[1]


def test_a_tap_that_opens_no_video_page_is_reported():
    from app.services.navigator import tap_suggestion

    dev = FakeDevice()
    dev.screens = [player_and_card(1200), screen(node(desc="Home screen", bounds=(0, 0, 1080, 2400)))]
    result = WatchResult()
    assert not tap_suggestion(dev, "Shaping a batard", result, sleep=lambda s: None)
    assert "no video page opened" in result.notes[-1]


def test_full_watch_of_a_suggestion_stops_before_the_end(client, agent, fakes, dispatcher):
    """Seen on a real phone: watching to the very end let YouTube autoplay the
    next video, so the suggestions the agent then picked from were gone."""
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client, suggestions_when_quota_out=True, watch_full_video=True,
                              max_video_minutes_to_watch=60)
    agent.device = SuggestDevice(GRAPH)
    agent.run_session(cid)
    with session_factory()() as db:
        watched = [a.message for a in db.scalars(select(ActivityLog).where(ActivityLog.event == "watched"))]
    assert watched and all("~582s" in w for w in watched), watched  # 602 s long, 20 s kept back


class ScrollingList(FakeDevice):
    """A long suggestions list: each swipe down shows the next card."""

    def __init__(self, titles: list[str]) -> None:
        super().__init__()
        self.titles, self.at = titles, 0

    def ui_elements(self):
        self._current = screen(
            node(desc="Video player", clickable=True, bounds=(0, 0, 1080, 600)),
            node(desc=card_desc(self.titles[self.at]), clickable=True, bounds=(0, 900, 1080, 1180)),
        )
        return parse_ui_dump(self._current)

    def swipe(self, x1, y1, x2, y2, duration_ms=400) -> None:
        super().swipe(x1, y1, x2, y2, duration_ms)
        self.at = min(self.at + (1 if y1 > y2 else -1), len(self.titles) - 1) if y1 > y2 else max(self.at - 1, 0)


def test_a_card_read_deep_in_the_list_can_still_be_tapped():
    """read_suggestions scrolls 4 times; the tap must be able to reach as far."""
    from app.agent.research import SUGGESTION_PAGES
    from app.services.navigator import tap_suggestion

    titles = [f"Bake number {i}" for i in range(SUGGESTION_PAGES + 1)]
    dev = ScrollingList(titles)
    assert tap_suggestion(dev, titles[-1], WatchResult(), sleep=lambda s: None, pages=SUGGESTION_PAGES + 2)


def test_a_suggestion_longer_than_the_watch_limit_is_played_up_to_the_limit(client, agent, fakes, dispatcher):
    """Seen on a real phone: in this niche most suggestions are full movies over
    the 40-minute limit, all were dropped, and the run found 'no new suggestions'."""
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client, suggestions_when_quota_out=True, watch_full_video=True,
                              max_video_minutes_to_watch=40)
    agent.device = SuggestDevice(GRAPH, lengths={"Sourdough starter day 1": "1 hour, 10 minutes, 5 seconds"})
    agent.run_session(cid)
    rows = suggested_rows(cid)
    assert rows and rows[0].title == "Sourdough starter day 1" and rows[0].duration_seconds == 4205
    with session_factory()() as db:
        watched = [a.message for a in db.scalars(select(ActivityLog).where(ActivityLog.event == "watched"))]
    assert "~2400s" in watched[0], watched  # the first 40 minutes


def test_an_empty_suggestions_page_says_why(client, agent, fakes, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client, suggestions_when_quota_out=True)
    agent.device = SuggestDevice({"seed": ["How to start sourdough baking at home"]})  # only the sample
    agent.run_session(cid)
    with session_factory()() as db:
        notes = [a.message for a in db.scalars(select(ActivityLog).where(ActivityLog.event == "suggestions"))]
    assert any("1 read, all already seen" in n for n in notes), notes


class TextlessSuggestDevice(SuggestDevice):
    """The newer watch-page layout seen on a real phone: the suggested-video cards
    expose no text and are not even marked tappable, so they can only be read
    from a screenshot and tapped where Claude saw them."""

    HEIGHT = 2340

    def _boxes(self):
        return [(t, 700 + i * 400, 1050 + i * 400) for i, t in enumerate(self.graph.get(self.on, []))]

    def _page(self) -> str:
        length = self.lengths.get(self.on, "10 minutes, 2 seconds").replace(",", "")
        return screen(
            node(desc="Video player", clickable=True, bounds=(0, 0, 1080, 600)),
            node(desc=f"0 minutes 3 seconds of {length}", cls="android.widget.SeekBar", clickable=True,
                 bounds=(0, 560, 1080, 640)),
            node(clickable=True, bounds=(0, 645, 1080, 695)),  # the title block (opens the description)
            node(bounds=(0, 640, 1080, self.HEIGHT), children=[  # the list under the player
                *[node(bounds=(0, top, 1080, bottom)) for _, top, bottom in self._boxes()],
                *self.extra,
            ]),
        )

    def screen_cards(self):
        """What Claude reads on the screenshot of the current page."""
        return [SimpleNamespace(title=t, channel="Baker", duration_seconds=602, views=12_000, age="2 weeks ago",
                                y_fraction=(top + 80) / self.HEIGHT) for t, top, _ in self._boxes()]

    extra: list = []

    def tap_seen(self, x: int, y: int):
        target = FakeDevice.tap_seen(self, x, y)
        hit = next((t for t, top, bottom in self._boxes() if top <= y <= bottom), None)
        if hit is not None:
            self.card_taps = getattr(self, "card_taps", []) + [hit]
            self.on = hit
        return target


def test_suggestions_are_read_from_a_screenshot_when_cards_have_no_text(client, agent, fakes, dispatcher):
    dispatcher.run_sessions_inline = False
    cid = quota_used_campaign(client, suggestions_when_quota_out=True)
    device = TextlessSuggestDevice(GRAPH)
    agent.device = device
    fakes["brain"].screen_cards = device.screen_cards
    agent.run_session(cid)
    assert [r.title for r in suggested_rows(cid)] == ["Sourdough starter day 1", "Shaping a batard"]
    assert fakes["brain"].screens_read >= 2
    assert device.card_taps == ["Sourdough starter day 1", "Shaping a batard"]  # never the gossip cards


def test_a_screenshot_tap_that_opens_another_video_is_caught():
    """The old page has a player too: the length now playing must match the card."""
    from app.services.navigator import tap_suggestion

    device = TextlessSuggestDevice(GRAPH, lengths={"Sourdough starter day 1": "1 hours 5 minutes 0 seconds"})
    result = WatchResult()
    reader = lambda jpeg: device.screen_cards()  # noqa: E731  (cards say 602 s; 3,900 s plays)
    assert not tap_suggestion(device, "Sourdough starter day 1", result, sleep=lambda s: None, reader=reader)
    assert "is playing" in result.notes[-1]


def test_a_screenshot_tap_never_lands_on_an_engagement_control():
    from app.services.navigator import tap_suggestion

    device = TextlessSuggestDevice(GRAPH)
    device.extra = [node(text="Subscribe", bounds=(0, 760, 1080, 840))]  # on the first card's title line
    result = WatchResult()
    reader = lambda jpeg: device.screen_cards()  # noqa: E731
    assert not tap_suggestion(device, "Sourdough starter day 1", result, sleep=lambda s: None, reader=reader)
    assert not getattr(device, "card_taps", [])
    assert "engagement control" in result.notes[-1]


def test_a_cut_off_title_read_again_whole_is_one_card():
    from app.services.navigator import read_suggestions

    device = TextlessSuggestDevice(GRAPH)
    pages = iter([
        [SimpleNamespace(title="The Popular Boy Chose the Quiet", channel=None, duration_seconds=764, views=None,
                         age=None, y_fraction=0.98)],
        [SimpleNamespace(title="The Popular Boy Chose the Quiet Girl… His Ex Went CRAZY!", channel="Shadavia",
                         duration_seconds=764, views=11000, age="20h ago", y_fraction=0.6)],
    ])
    cards = read_suggestions(device, WatchResult(), sleep=lambda s: None, pages=1, reader=lambda jpeg: next(pages))
    assert [(c.title, c.channel, c.page) for c in cards] == [
        ("The Popular Boy Chose the Quiet Girl… His Ex Went CRAZY!", "Shadavia", 1)]


def test_an_ad_before_the_tapped_suggestion_is_not_mistaken_for_another_video():
    """Seen on a real phone: right after the tap a 10 s ad played, and its length
    was taken for the video's."""
    from app.services.navigator import tap_suggestion

    class AdFirst(TextlessSuggestDevice):
        ad_reads = 0

        def _page(self):
            page = super()._page()
            if self.on != "seed" and self.ad_reads < 2:
                self.ad_reads += 1
                return page.replace("0 minutes 3 seconds of 10 minutes 2 seconds", "0 minutes 1 seconds of 10 seconds")
            return page

    device = AdFirst(GRAPH)
    result = WatchResult()
    reader = lambda jpeg: device.screen_cards()  # noqa: E731
    assert tap_suggestion(device, "Sourdough starter day 1", result, sleep=lambda s: None, reader=reader), result.notes
    assert device.on == "Sourdough starter day 1" and "press_back" not in device.log
