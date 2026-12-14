"""Guarded tap/swipe/open-app and YouTube research navigation."""

import subprocess

import pytest

from app.services.device import MIN_TAP_INTERVAL_S, AdbDeviceController, DeviceError
from app.services.navigator import watch_and_capture
from app.services.ui import EngagementBlocked, EngagementGuard, parse_ui_dump
from tests.fakes import PLAYER, FakeDevice, node, screen

URL = "https://www.youtube.com/watch?v=abcdefghijk"
NOSLEEP = lambda s: None  # noqa: E731


# ---------------------------------------------------------------- guard
def test_guard_blocks_engagement_controls():
    els = parse_ui_dump(PLAYER)
    guard = EngagementGuard()
    with pytest.raises(EngagementBlocked, match="engagement"):
        guard.check_tap(els, 100, 850)  # like button
    with pytest.raises(EngagementBlocked, match="engagement"):
        guard.check_tap(els, 900, 750)  # Subscribe
    assert guard.check_tap(els, 900, 670).text == "...more"


def test_guard_checks_labels_inside_the_tapped_container():
    xml = screen(node(clickable=True, bounds=(0, 0, 500, 200), children=[
        node(text="Comments 1.2K", bounds=(10, 10, 300, 60)),
    ]))
    with pytest.raises(EngagementBlocked):
        EngagementGuard().check_tap(parse_ui_dump(xml), 50, 30)


def test_guard_fails_closed_without_clickable_target():
    xml = screen(node(text="just text", bounds=(0, 0, 500, 200)))
    with pytest.raises(EngagementBlocked, match="No clickable"):
        EngagementGuard().check_tap(parse_ui_dump(xml), 50, 30)


@pytest.mark.parametrize("label", ["Skip ad", "No thanks", "Show transcript", "Dismiss", "...more", "Not now"])
def test_guard_allows_navigation_controls(label):
    xml = screen(node(text=label, clickable=True, bounds=(0, 0, 400, 100)))
    assert EngagementGuard().check_tap(parse_ui_dump(xml), 10, 10).text == label


@pytest.mark.parametrize(
    "label",
    ["Like", "Dislike this video", "Subscribe", "Add a comment...", "Share", "Save to playlist", "Join",
     "Super Thanks", "Report", "Turn on notifications", "Download", "Remix", "Live chat"],
)
def test_guard_blocks_every_engagement_label(label):
    xml = screen(node(desc=label, clickable=True, bounds=(0, 0, 400, 100)))
    with pytest.raises(EngagementBlocked):
        EngagementGuard().check_tap(parse_ui_dump(xml), 10, 10)


# ---------------------------------------------------------------- ADB controller
class Runner:
    def __init__(self, dump: str | None):
        self.dump = dump
        self.calls: list[list[str]] = []

    def __call__(self, args, timeout):
        self.calls.append(args)
        if "uiautomator" in args and "/dev/tty" in args:
            out = (self.dump + "UI hierchary dumped to: /dev/tty").encode() if self.dump else b"ERROR: null root node"
            return subprocess.CompletedProcess(args, 0, out, b"")
        if args[-2:] == ["cat", "/sdcard/research_ui.xml"]:
            return subprocess.CompletedProcess(args, 0, b"", b"")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    def inputs(self):
        return [c[c.index("input"):] for c in self.calls if "input" in c]


class FakeClock:
    def __init__(self):
        self.t = 100.0
        self.slept: list[float] = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def test_adb_tap_allowed_target_runs_input_tap():
    runner, clock = Runner(PLAYER), FakeClock()
    dev = AdbDeviceController("h:1", runner=runner, sleep=clock.sleep, clock=clock)
    dev.tap(900, 670)
    assert runner.inputs() == [["input", "tap", "900", "670"]]


def test_adb_tap_on_like_is_refused_and_never_sent():
    runner = Runner(PLAYER)
    dev = AdbDeviceController("h:1", runner=runner)
    with pytest.raises(EngagementBlocked):
        dev.tap(100, 850)
    assert runner.inputs() == []


def test_adb_tap_refused_when_ui_cannot_be_read():
    runner = Runner(None)
    dev = AdbDeviceController("h:1", runner=runner)
    with pytest.raises(EngagementBlocked, match="unavailable"):
        dev.tap(900, 670)
    assert runner.inputs() == []
    # It tried the file fallback before giving up
    assert any(c[-2:] == ["cat", "/sdcard/research_ui.xml"] for c in runner.calls)


def test_adb_taps_are_spaced_so_no_double_tap_is_possible():
    runner, clock = Runner(PLAYER), FakeClock()
    dev = AdbDeviceController("h:1", runner=runner, sleep=clock.sleep, clock=clock)
    dev.tap(900, 670)
    dev.tap(900, 670)
    assert clock.slept and clock.slept[0] == pytest.approx(MIN_TAP_INTERVAL_S)


def test_adb_swipe_rules():
    runner = Runner(PLAYER)
    dev = AdbDeviceController("h:1", runner=runner)
    dev.swipe(540, 1900, 540, 900, 500)
    assert runner.inputs() == [["input", "swipe", "540", "1900", "540", "900", "500"]]
    with pytest.raises(EngagementBlocked):
        dev.swipe(540, 900, 545, 905, 1500)  # effectively a long-press


def test_adb_open_app_allowlist():
    runner = Runner(PLAYER)
    dev = AdbDeviceController("h:1", runner=runner)
    dev.open_app("com.google.android.youtube")
    assert runner.calls[-1][-6:] == ["monkey", "-p", "com.google.android.youtube", "-c",
                                     "android.intent.category.LAUNCHER", "1"]
    with pytest.raises(DeviceError, match="not allowed"):
        dev.open_app("com.whatsapp")


# ---------------------------------------------------------------- navigator
AD = screen(
    node(text="Ad · 0:15", bounds=(0, 0, 300, 50)),
    node(text="Visit advertiser", clickable=True, bounds=(0, 500, 400, 560)),
    node(text="Skip ad", clickable=True, bounds=(800, 500, 1060, 560)),
)
UNSKIPPABLE_AD = screen(node(text="Ad · 0:05", bounds=(0, 0, 300, 50)))
POPUP = screen(node(text="Try YouTube Premium", bounds=(0, 0, 1080, 300)),
               node(text="No thanks", clickable=True, bounds=(100, 400, 500, 480)))
DESCRIPTION = screen(
    node(text="Description", bounds=(0, 0, 1080, 100)),
    node(text="In this video we bake bread", bounds=(0, 200, 1080, 300)),
)
DESCRIPTION_WITH_TRANSCRIPT = screen(
    node(text="Description", bounds=(0, 0, 1080, 100)),
    node(text="In this video we bake bread", bounds=(0, 200, 1080, 300)),
    node(text="Show transcript", clickable=True, bounds=(0, 1500, 1080, 1600)),
)
TRANSCRIPT_1 = screen(
    node(text="Transcript", bounds=(0, 0, 1080, 100)),
    node(text="0:01", bounds=(0, 200, 100, 250)), node(text="today we feed the starter", bounds=(120, 200, 1080, 250)),
    node(text="0:05", bounds=(0, 300, 100, 350)), node(text="hydration matters most", bounds=(120, 300, 1080, 350)),
)
TRANSCRIPT_2 = screen(
    node(text="Transcript", bounds=(0, 0, 1080, 100)),
    node(text="0:09", bounds=(0, 200, 100, 250)), node(text="then shape the loaf", bounds=(120, 200, 1080, 250)),
)


def test_navigator_skips_ads_dismisses_popups_and_reads_transcript():
    dev = FakeDevice()
    dev.screens = [
        AD,                    # skip ad
        POPUP,                 # dismiss
        PLAYER,                # nothing more to handle
        PLAYER,                # no ad on screen: read the transcript now
        PLAYER,                # transcript: find "...more"
        DESCRIPTION,           # no transcript button yet -> swipe
        DESCRIPTION_WITH_TRANSCRIPT,
        TRANSCRIPT_1,
        TRANSCRIPT_2,
        TRANSCRIPT_2,          # nothing new -> stop scrolling up
        TRANSCRIPT_2,          # nothing new -> stop scrolling down
    ]
    res = watch_and_capture(dev, URL, 60, 2, 600, sleep=NOSLEEP)
    assert res.ads_skipped == 1 and res.popups_dismissed == 1
    assert res.transcript == "today we feed the starter\nhydration matters most\nthen shape the loaf"
    taps = [e for e in dev.log if e.startswith("tap")]
    assert taps == ["tap Skip ad", "tap No thanks", "tap ...more", "tap Show transcript"]
    assert dev.log.count("back") == 2
    assert dev.log[-1] == "stop"


def test_navigator_waits_out_unskippable_ads():
    dev = FakeDevice()
    dev.screens = [UNSKIPPABLE_AD, UNSKIPPABLE_AD, PLAYER]
    waits = []
    res = watch_and_capture(dev, URL, 30, 1, 600, read_transcript=False, sleep=waits.append)
    assert waits.count(5) == 2
    assert res.ads_skipped == 0 and len(res.frames) == 1


def test_navigator_without_transcript_button_backs_out():
    dev = FakeDevice()
    dev.screens = [PLAYER, PLAYER, PLAYER] + [DESCRIPTION] * 5
    res = watch_and_capture(dev, URL, 30, 1, 600, sleep=NOSLEEP)  # 1 frame: no between-frame check
    assert res.transcript is None
    assert any("Show transcript" in n for n in res.notes)
    assert dev.log.count("back") == 1 and dev.log[-1] == "stop"


def test_navigator_never_taps_engagement_even_if_matched():
    """A pop-up button that is actually an engagement control is refused by the guard."""
    tricky = screen(node(text="Subscribe", desc="Not now", clickable=True, bounds=(0, 0, 400, 100)))
    dev = FakeDevice()
    dev.screens = [tricky, PLAYER]
    res = watch_and_capture(dev, URL, 30, 1, 600, read_transcript=False, sleep=NOSLEEP)
    assert not any(e.startswith("tap") for e in dev.log)
    assert any("engagement" in n for n in res.notes)


def test_navigator_opens_app_when_intent_fails():
    class Flaky(FakeDevice):
        calls = 0

        def open_video(self, url):
            Flaky.calls += 1
            if Flaky.calls == 1:
                raise DeviceError("Activity not started")
            super().open_video(url)

    dev = Flaky()
    res = watch_and_capture(dev, URL, 30, 1, 600, navigate=False, sleep=NOSLEEP)
    assert "open_app com.google.android.youtube" in dev.log and len(res.frames) == 1


# ---------------------------------------------------------------- typing / in-app search
from app.services.navigator import parse_result_desc, search_in_app  # noqa: E402
from app.services.ui import sanitize_search_query  # noqa: E402
from tests.fakes import COMMENT_BOX, HOME, SEARCH_BOX, results_screen  # noqa: E402


def test_typing_only_into_the_search_box():
    guard = EngagementGuard()
    assert "search_edit_text" in guard.check_text_input(parse_ui_dump(SEARCH_BOX)).resource_id
    with pytest.raises(EngagementBlocked, match="engagement"):
        guard.check_text_input(parse_ui_dump(COMMENT_BOX))
    with pytest.raises(EngagementBlocked, match="No focused"):
        guard.check_text_input(parse_ui_dump(PLAYER))
    other = screen(node(text="Your name", cls="android.widget.EditText", focused=True, bounds=(0, 0, 500, 100)))
    with pytest.raises(EngagementBlocked, match="not the YouTube search box"):
        guard.check_text_input(parse_ui_dump(other))


def test_search_query_is_sanitized_for_the_device_shell():
    assert sanitize_search_query("sourdough; rm -rf / && `x` 'starter'") == "sourdough rm -rf x starter"
    assert len(sanitize_search_query("a" * 300)) == 100
    with pytest.raises(EngagementBlocked):
        sanitize_search_query("¿¡$$$!?")


def test_adb_type_search_checks_focus_then_types_and_submits():
    runner = Runner(SEARCH_BOX)
    dev = AdbDeviceController("h:1", runner=runner)
    assert dev.type_search("sourdough starter tips") == "sourdough starter tips"
    assert runner.inputs() == [["input", "text", "sourdough%sstarter%stips"], ["input", "keyevent", "KEYCODE_ENTER"]]


def test_adb_type_search_refused_in_comment_box():
    runner = Runner(COMMENT_BOX)
    dev = AdbDeviceController("h:1", runner=runner)
    with pytest.raises(EngagementBlocked):
        dev.type_search("great video")
    assert runner.inputs() == []


def test_parse_result_desc():
    assert parse_result_desc(
        "Shaping a boule - 8 minutes - Go to channel - Bread Lab - 3.4K views - 1 day ago - play video"
    ) == ("Shaping a boule", "Bread Lab")
    assert parse_result_desc("Search") is None
    assert parse_result_desc("Ad - Buy flour - 1M views") is None
    # Format read from the real app (YouTube 21.49 on Android 14).
    assert parse_result_desc(
        "How to Make a FACELESS YouTube Channel - Full Course - 12 minutes, 30 seconds - "
        "Go to channel Tube Wealth  - Tube Wealth  - 611 thousand views - 3 years ago - play video"
    ) == ("How to Make a FACELESS YouTube Channel - Full Course", "Tube Wealth")


def test_search_in_app_reads_results_in_order():
    dev = FakeDevice()
    dev.screens = [
        HOME,                                             # interruptions check
        HOME,                                             # find search button
        SEARCH_BOX,                                       # (current screen while typing)
        results_screen("Starter basics", "Feeding a levain"),     # pop-up check
        results_screen("Starter basics", "Feeding a levain"),
        results_screen("Feeding a levain", "Hydration explained"),
        results_screen("Feeding a levain", "Hydration explained"),
        results_screen("Hydration explained"),
        results_screen("Hydration explained"),
    ]
    # The tap on the search button happens on HOME; typing happens on SEARCH_BOX.
    orig_tap = dev.tap

    def tap(x, y):
        target = orig_tap(x, y)
        dev.ui_elements()  # the app moves to the search box
        return target

    dev.tap = tap
    found = search_in_app(dev, "levain feeding", sleep=NOSLEEP)
    assert [r.title for r in found.results] == ["Starter basics", "Feeding a levain", "Hydration explained"]
    assert [r.rank for r in found.results] == [1, 2, 3]
    assert found.results[0].channel == "Baker"
    assert "tap Search com.google.android.youtube:id/menu_item_1" in dev.log
    assert "type levain feeding" in dev.log
    assert dev.log[0] == "open_app com.google.android.youtube" and dev.log[-1] == "stop"


def test_search_in_app_without_search_button_gives_up_cleanly():
    dev = FakeDevice()
    found = search_in_app(dev, "q", sleep=NOSLEEP)
    assert found.results == [] and any("search button" in n for n in found.notes)
    assert not any(e.startswith("type") for e in dev.log) and dev.log[-1] == "stop"


def test_full_length_watch_checks_for_mid_roll_ads():
    dev = FakeDevice()
    dev.screens = [PLAYER, PLAYER, AD, PLAYER, PLAYER]
    res = watch_and_capture(dev, URL, 1200, 4, 1200, read_transcript=False, sleep=NOSLEEP)
    assert res.ads_skipped == 1
    assert len(res.frames) == 4 and res.watched_seconds == 1195


def test_open_from_search_taps_the_wanted_video_only():
    from app.services.navigator import WatchResult, open_from_search
    from tests.fakes import results_screen

    dev = FakeDevice()
    dev.app_results = lambda q: ["Starter basics", "Feeding a levain"]
    res = WatchResult()
    assert open_from_search(dev, "levain", "Feeding a levain", res, sleep=NOSLEEP)
    assert res.opened_from_search and "tap Feeding a levain" in " ".join(dev.log)

    # The list moves between reading the screen and the tap: the agent notices
    # the wrong card, goes back and reports failure (the caller then opens the
    # video directly).
    dev = FakeDevice()
    dev.app_results = lambda q: ["Starter basics", "Feeding a levain"]
    orig_tap = dev.tap

    def shifted_tap(x, y):
        dev._current = results_screen("Hydration explained", "Starter basics")
        return orig_tap(x, y)

    dev.tap = lambda x, y: (orig_tap(x, y) if "menu_item_1" in str(dev._current) else shifted_tap(x, y))
    res = WatchResult()
    assert not open_from_search(dev, "levain", "Feeding a levain", res, sleep=NOSLEEP)
    assert not res.opened_from_search and "back" in dev.log
    assert any("the list moved" in n for n in res.notes)


def test_watch_stops_when_the_phone_goes_away():
    from app.services.navigator import watch_and_capture

    dev = FakeDevice()
    slept = []

    def gone():
        raise DeviceError("device_unreachable")

    dev.screenshot = gone
    with pytest.raises(DeviceError, match="stopped responding"):
        watch_and_capture(dev, "https://www.youtube.com/watch?v=abc", 1800, 6, 2400, navigate=False,
                          sleep=slept.append)
    assert sum(slept) < 1800 and dev.log[-1] == "stop"


AD_WITH_NESTED_SKIP = screen(
    node(desc="Video player", clickable=True, bounds=(0, 0, 1080, 600)),
    node(text="Ad · 0:15", bounds=(20, 520, 200, 560)),
    # The label is not clickable itself; its container is.
    node(clickable=True, bounds=(820, 480, 1060, 560),
         children=(node(text="Skip", bounds=(840, 490, 1040, 550)),)),
)
SPONSORED_CARD_BELOW = screen(
    node(desc="Video player", clickable=True, bounds=(0, 0, 1080, 600)),
    node(text="Sponsored", bounds=(30, 2000, 200, 2040)),
    node(desc="Visit site", clickable=True, bounds=(550, 2100, 1040, 2200)),
)


def _skip_returns_to_video(dev):
    orig = dev.tap

    def tap(x, y):
        target = orig(x, y)
        dev._current = PLAYER  # the ad ends once Skip is tapped
        dev.screens.clear()
        return target

    dev.tap = tap


def test_nested_skip_label_is_tapped():
    from app.services.navigator import WatchResult, handle_interruptions

    dev = FakeDevice()
    dev.screens = [AD_WITH_NESTED_SKIP]
    _skip_returns_to_video(dev)
    res = WatchResult()
    handle_interruptions(dev, res, NOSLEEP)
    assert res.ads_skipped == 1 and any(e.startswith("tap") for e in dev.log)


def test_sponsored_card_under_the_video_is_not_an_ad():
    from app.services.navigator import WatchResult, handle_interruptions

    dev = FakeDevice()
    dev.screens = [SPONSORED_CARD_BELOW]
    res = WatchResult()
    assert handle_interruptions(dev, res, NOSLEEP) == 0
    assert not any(e.startswith("tap") for e in dev.log) and not res.notes


def test_mid_roll_ads_are_skipped_between_frames():
    from app.services.navigator import watch_and_capture

    dev = FakeDevice()
    # pre-roll check: clean; then 20 minutes between the two frames, with an
    # ad appearing a few minutes in.
    dev.screens = [PLAYER] * 6 + [AD_WITH_NESTED_SKIP]
    _skip_returns_to_video(dev)
    res = watch_and_capture(dev, "https://www.youtube.com/watch?v=abc", 2400, 2, 3000, read_transcript=False,
                            sleep=NOSLEEP)
    assert res.ads_skipped == 1


def test_ad_policy_plays_n_of_every_10_in_full_in_a_fixed_rotation():
    from app.services.navigator import AdPolicy

    ads = AdPolicy(watch_in_full_per_10=3)
    pattern = []
    for _ in range(20):
        ads.ad_on_screen()
        pattern.append(ads.current_full)
        ads.ad_gone()
    assert pattern == ([True] * 3 + [False] * 7) * 2


def test_skip_waits_the_configured_seconds_first():
    from app.services.navigator import AdPolicy, WatchResult, handle_interruptions

    dev = FakeDevice()
    dev.screens = [AD_WITH_NESTED_SKIP, AD_WITH_NESTED_SKIP]
    _skip_returns_to_video(dev)
    slept = []
    res = WatchResult()
    handle_interruptions(dev, res, slept.append, ads=AdPolicy(skip_after_seconds=8))
    assert slept[0] == 8 and res.ads_skipped == 1


def test_an_ad_chosen_to_play_in_full_is_not_skipped():
    from app.services.navigator import AdPolicy, WatchResult, handle_interruptions

    dev = FakeDevice()
    dev.screens = [AD_WITH_NESTED_SKIP]
    res = WatchResult()
    ads = AdPolicy(watch_in_full_per_10=3)
    handle_interruptions(dev, res, NOSLEEP, ads=ads)
    assert res.ads_skipped == 0 and res.ads_watched == 1
    assert not any(e.startswith("tap") for e in dev.log)
    # Still the same ad at the next check: not counted again.
    dev.screens = [AD_WITH_NESTED_SKIP]
    handle_interruptions(dev, res, NOSLEEP, ads=ads)
    assert res.ads_watched == 1 and ads.seen == 1


WATCH_PAGE_UNLABELLED_TITLE = screen(
    node(desc="Video player", bounds=(0, 66, 1080, 674)),
    node(desc="0 minutes 16 seconds of 3 minutes 33 seconds", cls="android.widget.SeekBar", clickable=True,
         bounds=(0, 622, 1080, 721)),
    # The title block has no label; it holds the view/like counts.
    node(clickable=True, bounds=(0, 674, 1080, 868), children=(
        node(text="1.8B views", cls="android.widget.TextView", bounds=(314, 802, 485, 846)),
        node(text="19M likes", cls="android.widget.TextView", bounds=(485, 802, 628, 846)),
    )),
    node(desc="like this video along with 19,534,548 other people", clickable=True, bounds=(515, 868, 628, 1000)),
)
DESCRIPTION_PANEL = screen(
    node(desc="Video player", bounds=(0, 66, 1080, 674)),
    node(desc="Show transcript", clickable=True, bounds=(44, 2006, 1036, 2116)),
)


def transcript_panel(*rows):
    return screen(
        node(desc="Video player", bounds=(0, 66, 1080, 674)),
        node(desc="1 minute 0 seconds of 3 minutes 33 seconds", cls="android.widget.SeekBar", clickable=True,
             bounds=(0, 622, 1080, 721)),
        node(text="Transcript", bounds=(198, 741, 452, 805)),
        *[node(desc=f"{t} {line}", bounds=(44, 842 + i * 200, 1036, 1000 + i * 200)) for i, (t, line) in enumerate(rows)],
    )


def test_transcript_read_from_the_real_app_layout():
    from app.services.navigator import WatchResult, read_transcript_panel

    dev = FakeDevice()
    opened_mid_video = transcript_panel(("1 minute, 9 seconds", "Inside we both know"),
                                        ("1 minute, 17 seconds", "And if you ask me"))
    start = transcript_panel(("1 second", "We're no strangers to love"), ("18 seconds", "A full commitment"),
                             ("43 seconds", "I just wanna tell you"))
    dev.screens = [WATCH_PAGE_UNLABELLED_TITLE, DESCRIPTION_PANEL, DESCRIPTION_PANEL,
                   opened_mid_video, start, start, opened_mid_video]
    res = WatchResult()
    text = read_transcript_panel(dev, res, NOSLEEP)
    assert text.splitlines() == ["We're no strangers to love", "A full commitment", "I just wanna tell you",
                                 "Inside we both know", "And if you ask me"], res.notes
    taps = [e for e in dev.log if e.startswith("tap")]
    assert taps[0].startswith("tap ") and "like this video" not in " ".join(taps)
    assert "tap Show transcript" in taps


def test_guard_still_refuses_like_controls_but_not_a_like_count():
    from app.services.ui import EngagementBlocked, EngagementGuard, parse_ui_dump

    g = EngagementGuard()
    els = parse_ui_dump(WATCH_PAGE_UNLABELLED_TITLE)
    assert g.check_tap(els, 540, 740).bounds == (0, 674, 1080, 868)  # title block with "19M likes" inside
    with pytest.raises(EngagementBlocked):
        g.check_tap(els, 570, 930)  # the like button
    counted = parse_ui_dump(screen(node(text="19M likes", clickable=True, bounds=(0, 0, 300, 100))))
    with pytest.raises(EngagementBlocked):
        g.check_tap(counted, 100, 50)  # a clickable "likes" element is still treated as a control


def test_transcript_is_read_early_and_skipped_on_short_videos():
    from app.services.navigator import watch_and_capture

    dev = FakeDevice()
    start = transcript_panel(("1 second", "line one"), ("18 seconds", "line two"), ("43 seconds", "line three"))
    dev.screens = [PLAYER, PLAYER, WATCH_PAGE_UNLABELLED_TITLE, DESCRIPTION_PANEL, DESCRIPTION_PANEL,
                   start, start, start]
    res = watch_and_capture(dev, "https://www.youtube.com/watch?v=abc", 1200, 3, 1500, sleep=NOSLEEP)
    assert res.transcript and res.transcript.startswith("line one")
    shots = [i for i, e in enumerate(dev.log) if e == "screenshot"]
    opened = dev.log.index("tap Show transcript")
    assert shots[0] < opened < shots[1]  # read after the first frame, not at the end

    dev = FakeDevice()
    res = watch_and_capture(dev, "https://www.youtube.com/watch?v=abc", 200, 3, 200, sleep=NOSLEEP)
    assert res.transcript is None and any("too little of the video left" in n for n in res.notes)


def test_title_block_found_under_the_player_without_a_view_count():
    from app.services.navigator import _title_block
    from app.services.ui import parse_ui_dump

    els = parse_ui_dump(screen(
        node(desc="Video player", rid="com.google.android.youtube:id/watch_player", bounds=(0, 66, 1080, 876)),
        node(desc="0 minutes 13 seconds of 15 minutes 4 seconds", cls="android.widget.SeekBar", clickable=True,
             bounds=(0, 824, 1080, 923)),
        node(clickable=True, bounds=(0, 876, 1080, 1070)),
        node(clickable=True, bounds=(33, 1004, 205, 1048)),
        node(desc="Stanford 2.22M subscribers", clickable=True, bounds=(33, 1070, 121, 1202)),
        node(clickable=True, bounds=(33, 1224, 1047, 1450)),
    ))
    assert _title_block(els).bounds == (0, 876, 1080, 1070)


def test_ad_text_is_never_taken_as_a_transcript():
    from app.services.navigator import _transcript_rows
    from app.services.ui import parse_ui_dump

    ad = parse_ui_dump(screen(node(text="Sponsored"), node(text="Visit advertiser"), node(text="Sponsored · 0:01"),
                              node(text="Suspension Parts Replacement!")))
    assert _transcript_rows(ad) == []


def test_transcript_waits_for_the_ad_to_end(monkeypatch):
    from app.services import navigator

    answers = [True, False]  # an ad at the first frame, gone by the second
    monkeypatch.setattr(navigator, "_ad_on_screen", lambda device: answers.pop(0))
    read_at = []
    monkeypatch.setattr(navigator, "read_transcript_panel",
                        lambda device, result, sleep: read_at.append(device.log.count("screenshot")) or "text")
    dev = FakeDevice()
    res = navigator.watch_and_capture(dev, "https://www.youtube.com/watch?v=abc", 1200, 3, 1500, sleep=NOSLEEP)
    assert res.transcript == "text" and read_at == [2] and answers == []


def test_screenshot_tap_guard():
    """Where no tappable element is exposed, a tap is allowed only on a spot with
    no engagement control; where one is exposed, the normal check applies."""
    from app.services.ui import EngagementBlocked, EngagementGuard, parse_ui_dump
    from tests.fakes import node, screen

    guard = EngagementGuard()
    els = parse_ui_dump(screen(node(bounds=(0, 640, 1080, 2340), children=[
        node(bounds=(0, 700, 1080, 1050)),
        node(text="Subscribe", bounds=(0, 1100, 400, 1160)),
        node(desc="like this video", clickable=True, bounds=(500, 1100, 700, 1160)),
    ])))
    assert guard.check_screenshot_tap(els, 480, 800)
    with pytest.raises(EngagementBlocked):
        guard.check_screenshot_tap(els, 200, 1130)  # plain-text Subscribe
    with pytest.raises(EngagementBlocked):
        guard.check_screenshot_tap(els, 600, 1130)  # a real like button
    with pytest.raises(EngagementBlocked):
        guard.check_tap(els, 480, 800)  # the normal tap still needs a tappable element


def test_closing_the_transcript_stops_backing_once_the_panel_is_gone():
    """One Back can close both panels; a second Back would leave the watch page
    (and drop the video into a picture-in-picture window on the home screen)."""
    from app.services.navigator import WatchResult, read_transcript_panel

    dev = FakeDevice()
    panel = transcript_panel(("1 second", "We're no strangers to love"), ("18 seconds", "A full commitment"),
                             ("43 seconds", "I just wanna tell you"))
    dev.screens = [WATCH_PAGE_UNLABELLED_TITLE, DESCRIPTION_PANEL, DESCRIPTION_PANEL,
                   panel, panel, panel, WATCH_PAGE_UNLABELLED_TITLE]
    res = WatchResult()
    assert read_transcript_panel(dev, res, NOSLEEP)
    assert dev.log.count("back") == 1
    assert not any(e.startswith("open_app") for e in dev.log)


def test_closing_the_transcript_reopens_the_app_if_it_left_the_watch_page():
    from app.services.navigator import WatchResult, read_transcript_panel

    home_screen = screen(node(text="Gallery", clickable=True, bounds=(300, 1500, 420, 1650)))
    dev = FakeDevice()
    panel = transcript_panel(("1 second", "We're no strangers to love"), ("18 seconds", "A full commitment"),
                             ("43 seconds", "I just wanna tell you"))
    dev.screens = [WATCH_PAGE_UNLABELLED_TITLE, DESCRIPTION_PANEL, DESCRIPTION_PANEL,
                   panel, panel, panel, DESCRIPTION_PANEL, home_screen]
    res = WatchResult()
    read_transcript_panel(dev, res, NOSLEEP)
    assert dev.log.count("back") == 2
    assert "open_app com.google.android.youtube" in dev.log
    assert any("left the video page" in n for n in res.notes)
