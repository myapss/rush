"""Research navigation in the YouTube Android app.

Uses the device's guarded tap/swipe/search-typing to:
  * search in the YouTube app and read the result list a viewer would see,
  * skip skippable ads and dismiss pop-ups (so captured frames show the video),
  * open the description panel and its "Show transcript" view and read the
    transcript text from the UI hierarchy (no OCR needed).

All selectors are best-effort matches on visible text / content descriptions
of the YouTube app; they have NOT been verified on a DeviceFarm phone and may
need adjusting for the installed app version and language (English assumed).
Every step is optional: on failure the agent continues with what it has.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field

from app.services.device import DeviceController, DeviceError, Frame, to_jpeg
from app.services.ui import EngagementBlocked, UiElement, find

log = logging.getLogger(__name__)

POPUP_BUTTONS = r"^(no thanks|not now|dismiss|close|maybe later|got it|skip trial|cancel|don.?t allow)$"
SKIP_AD = r"^skip( ad| ads)?$|^skip ad|skip ads?$"
AD_SHOWING = re.compile(r"^ad\b|^ad ·|sponsored|visit advertiser|^ad \d", re.IGNORECASE)
DESCRIPTION_BUTTON = r"(\.\.\.|…)\s*more$|^more$|show more|expand description|^description$"
TRANSCRIPT_BUTTON = r"show transcript|^transcript$"
TIMESTAMP = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$")
# Panel chrome that is not part of what was said.
PANEL_CHROME = re.compile(r"^(transcript|description|search transcript|close|more actions|chapters|english.*|auto-generated.*)$", re.IGNORECASE)
NAV_ERRORS = (DeviceError, EngagementBlocked)


@dataclass
class WatchResult:
    frames: list[Frame] = field(default_factory=list)
    transcript: str | None = None
    ads_skipped: int = 0
    ads_watched: int = 0
    popups_dismissed: int = 0
    notes: list[str] = field(default_factory=list)
    watched_seconds: int = 0
    opened_from_search: bool = False

    def summary(self) -> str:
        parts = [f"{len(self.frames)} frames"]
        if self.ads_skipped:
            parts.append(f"{self.ads_skipped} ad(s) skipped")
        if self.ads_watched:
            parts.append(f"{self.ads_watched} ad(s) watched in full")
        if self.popups_dismissed:
            parts.append(f"{self.popups_dismissed} pop-up(s) dismissed")
        parts.append("transcript read" if self.transcript else "no transcript")
        if self.opened_from_search:
            parts.insert(0, "opened from in-app search")
        return ", ".join(parts)


def _screen(elements: list[UiElement]) -> tuple[int, int]:
    widths = [e.bounds[2] for e in elements] or [1080]
    heights = [e.bounds[3] for e in elements] or [2400]
    return max(widths), max(heights)


def _tap(device: DeviceController, el: UiElement, result: WatchResult, what: str) -> bool:
    try:
        x, y = el.center
        device.tap(x, y)
        return True
    except NAV_ERRORS as exc:
        result.notes.append(f"{what}: {exc}")
        return False


def dismiss_popups(device: DeviceController, result: WatchResult, sleep, max_taps: int = 2) -> None:
    """Close pop-ups and banners (Dismiss, Not now, Don't allow ...) without
    waiting for ads, e.g. on the search results screen."""
    for _ in range(max_taps):
        try:
            popup = find(device.ui_elements(), POPUP_BUTTONS)
        except DeviceError as exc:
            result.notes.append(f"cannot read screen: {exc}")
            return
        if not popup or not _tap(device, popup, result, "dismiss pop-up"):
            return
        result.popups_dismissed += 1
        sleep(1)


@dataclass
class AdPolicy:
    """How ads are handled during a run (the user's settings, not randomness):
    ads 1..watch_in_full_per_10 of every 10 play to the end; the others are
    skipped `skip_after_seconds` after their Skip button appears."""

    skip_after_seconds: int = 0
    watch_in_full_per_10: int = 0
    seen: int = 0
    in_ad: bool = False
    current_full: bool = False
    waited: bool = False

    def ad_on_screen(self) -> bool:
        """Note that an ad is showing; True when it is a new ad."""
        if self.in_ad:
            return False
        self.in_ad = True
        self.waited = False
        self.seen += 1
        self.current_full = (self.seen - 1) % 10 < max(0, min(10, self.watch_in_full_per_10))
        return True

    def ad_gone(self) -> None:
        self.in_ad = False


AD_CHECK_EVERY_S = 30
# Reading the transcript panel over DeviceFarm's HTTPS API takes ~3-4 minutes
# of playback; skip it when less than this is left, so autoplay never starts.
TRANSCRIPT_MIN_LEFT_S = 360  # while watching, look for ads and pop-ups this often


def _find_skip(elements: list[UiElement]) -> UiElement | None:
    """The ad's Skip button. In the app the 'Skip' label can sit inside a
    clickable container, so short non-clickable labels count too (the tap
    then lands on the container)."""
    hit = find(elements, SKIP_AD)
    if hit is not None:
        return hit
    rx = re.compile(SKIP_AD, re.IGNORECASE)
    for el in elements:
        label = (el.text or el.desc).strip()
        if label and len(label) <= 20 and rx.search(label):
            return el
    return None


def _ad_playing(elements: list[UiElement]) -> bool:
    """An ad in the video player, not a 'Sponsored' card further down the page."""
    _, height = _screen(elements)
    return any(
        (AD_SHOWING.search(e.text) or AD_SHOWING.search(e.desc)) and e.bounds[1] < height * 0.4
        for e in elements
    )


def _ad_on_screen(device: DeviceController) -> bool:
    try:
        elements = device.ui_elements()
    except DeviceError:
        return True  # cannot tell: try later
    return _find_skip(elements) is not None or _ad_playing(elements)


def watch_wait(device: DeviceController, result: WatchResult, sleep, seconds: int, navigate: bool,
               ads: AdPolicy | None = None) -> None:
    """Keep watching for `seconds`, checking for ads and pop-ups every
    AD_CHECK_EVERY_S, so mid-roll ads are handled as they appear."""
    left = seconds
    while left > 0:
        step = min(AD_CHECK_EVERY_S, left)
        sleep(step)
        left -= step
        if navigate and left > 0:
            handle_interruptions(device, result, sleep, max_polls=4, quiet=True, ads=ads)


def handle_interruptions(device: DeviceController, result: WatchResult, sleep, max_polls: int = 6,
                         quiet: bool = False, ads: AdPolicy | None = None) -> int:
    """Skip skippable ads (per the AdPolicy) and dismiss pop-ups. Returns
    seconds spent waiting."""
    ads = ads if ads is not None else AdPolicy()
    waited = 0
    for _ in range(max_polls):
        try:
            elements = device.ui_elements()
        except DeviceError as exc:
            result.notes.append(f"cannot read screen: {exc}")
            return waited
        popup = find(elements, POPUP_BUTTONS)
        if popup and _tap(device, popup, result, "dismiss pop-up"):
            result.popups_dismissed += 1
            sleep(1)
            continue
        skip = _find_skip(elements)
        if skip is None and not _ad_playing(elements):
            ads.ad_gone()
            return waited
        if ads.ad_on_screen() and ads.current_full:
            result.ads_watched += 1
        if ads.current_full:
            return waited  # let this ad play; the next check comes AD_CHECK_EVERY_S later
        if skip is not None:
            if ads.skip_after_seconds > 0 and not ads.waited:
                ads.waited = True
                sleep(ads.skip_after_seconds)  # the user's "wait before skipping" setting
                waited += ads.skip_after_seconds
                continue  # read the screen again: the ad may have ended
            if _tap(device, skip, result, "skip ad"):
                result.ads_skipped += 1
                ads.ad_gone()
                sleep(2)
                continue
        sleep(5)  # unskippable ad, or the skip button has not appeared yet
        waited += 5
    if not quiet:
        result.notes.append("an ad was still showing after waiting")
    return waited


def wait_out_ads(device: DeviceController, result: WatchResult, sleep, ads: AdPolicy | None = None,
                 max_wait_s: int = 150) -> bool:
    """Wait until no ad is playing in the player, skipping skippable ones per
    the AdPolicy and letting the others play out. An ad (and its details panel)
    covers the suggestions under the player, and pausing during an ad pauses
    the ad itself, so this comes before pausing or reading the page.
    False if an ad is still showing after `max_wait_s`."""
    ads = ads if ads is not None else AdPolicy()
    waited = 0
    while True:
        try:
            elements = device.ui_elements()
        except DeviceError as exc:
            result.notes.append(f"cannot read screen: {exc}")
            return False
        if _find_skip(elements) is None and not _ad_playing(elements):
            ads.ad_gone()
            return True
        if waited >= max_wait_s:
            result.notes.append(f"an ad was still showing after {max_wait_s} s")
            return False
        waited += handle_interruptions(device, result, sleep, max_polls=2, quiet=True, ads=ads)
        sleep(5)
        waited += 5


TIMED_LINE = re.compile(
    r"^(?:(\d+) hours?,? )?(?:(\d+) minutes?,? )?(\d+) seconds?\s+(.+)$", re.IGNORECASE | re.DOTALL
)
VIEWS_STAT = re.compile(r"\bviews?\b", re.IGNORECASE)


def _timed_line(el: UiElement) -> tuple[int, str] | None:
    """(second, text) for a transcript row such as
    "1 minute, 9 seconds Inside we both know..." (the app's content-desc).
    The player's progress bar ("16 seconds of 3 minutes 33 seconds") is not."""
    if "SeekBar" in el.class_name or el.clickable:
        return None
    for raw in (el.desc, el.text):
        m = TIMED_LINE.match(raw.strip()) if raw else None
        if m:
            h, mnt, sec, text = m.groups()
            if text.lower().startswith("of "):
                return None
            return int(h or 0) * 3600 + int(mnt or 0) * 60 + int(sec), text.strip()
    return None


def _title_block(elements: list[UiElement]) -> UiElement | None:
    """The clickable, unlabelled block holding the title: the one with the
    view count inside it, or else the full-width block right under the
    player (the count is not always exposed)."""
    unlabelled = [e for e in elements if e.clickable and not e.label and e.area > 0]
    with_views = [e for e in unlabelled
                  if any(VIEWS_STAT.search(c.text) for c in e.walk() if c is not e and not c.clickable)]
    if with_views:
        return min(with_views, key=lambda e: e.area)
    player = next((e for e in elements if e.desc == "Video player" or e.resource_id.endswith("watch_player")), None)
    if player is None:
        return None
    width, _ = _screen(elements)
    below = [e for e in unlabelled
             if player.bounds[3] - 5 <= e.bounds[1] <= player.bounds[3] + 150
             and (e.bounds[2] - e.bounds[0]) >= width * 0.9]
    return min(below, key=lambda e: e.bounds[1]) if below else None


def _clock_seconds(stamp: str) -> int:
    seconds = 0
    for part in stamp.split(":"):
        seconds = seconds * 60 + int(part)
    return seconds


def _transcript_rows(elements: list[UiElement]) -> list[tuple[int, str]]:
    """Transcript rows on screen, each with its time. Current app: one node
    "1 minute, 9 seconds <text>". Older layout: a "1:09" node with the text
    node beside it on the same line. Anything else is ignored."""
    rows = [r for r in (_timed_line(e) for e in elements) if r is not None]
    stamps = [e for e in elements if TIMESTAMP.match(e.text.strip())]
    for stamp in stamps:
        y1, y2 = stamp.bounds[1], stamp.bounds[3]
        for e in elements:
            text = e.text.strip()
            if (e is stamp or len(text) < 2 or TIMESTAMP.match(text) or PANEL_CHROME.match(text)
                    or e.bounds[0] < stamp.bounds[2] - 5):
                continue
            if y1 <= (e.bounds[1] + e.bounds[3]) // 2 <= y2:
                rows.append((_clock_seconds(stamp.text.strip()), text))
                break
    return rows


def _open_description(device: DeviceController, elements: list[UiElement], result: WatchResult) -> bool:
    """Open the description panel: a '...more' button where the app labels
    one, else the title block under the player (it carries no label; it is
    the clickable area that also shows the view count)."""
    button = find(elements, DESCRIPTION_BUTTON)
    if button is not None:
        return _tap(device, button, result, "open description")
    block = _title_block(elements)
    if block is None:
        return False
    x1, y1, x2, y2 = block.bounds
    stat_tops = [c.bounds[1] for c in block.walk() if c is not block and VIEWS_STAT.search(c.text)]
    title_bottom = min(stat_tops) if stat_tops else y1 + (y2 - y1) // 2
    try:
        device.tap((x1 + x2) // 2, y1 + max(10, (title_bottom - y1) // 2))  # the title line
        return True
    except NAV_ERRORS as exc:
        result.notes.append(f"open description: {exc}")
        return False


# A description or transcript panel is still open over the watch page.
PANEL_OPEN = r"^(transcript|description|show transcript|search transcript)$"


def _panel_open(elements: list[UiElement]) -> bool:
    return find(elements, PANEL_OPEN, clickable_only=False) is not None or bool(_transcript_rows(elements))


def _close_panels(device: DeviceController, result: WatchResult, sleep, backs: int) -> None:
    """Close what was opened with Back, but only while a panel is still open.
    One Back too many leaves the watch page: a video opened by link then drops
    to the home screen in a picture-in-picture window, and the frames taken
    after that show the home screen. If that happened anyway, bring the app
    back to the front."""
    for i in range(backs):
        try:
            if i > 0 and not _panel_open(device.ui_elements()):
                break
            device.press_back()
            sleep(1)
        except DeviceError:
            pass
    if not on_watch_page(device):
        result.notes.append("transcript: closing the panel left the video page; reopened the app")
        try:
            device.open_app(getattr(device, "youtube_package", None) or "com.google.android.youtube")
            sleep(2)
        except DeviceError as exc:
            result.notes.append(f"transcript: could not reopen the app: {exc}")


def read_transcript_panel(device: DeviceController, result: WatchResult, sleep, pages: int = 8) -> str | None:
    """Open the description -> "Show transcript" and read the transcript.
    The panel opens at the current playback position, so it is scrolled up
    to the start first, then read downwards."""
    try:
        elements = device.ui_elements()
    except DeviceError as exc:
        result.notes.append(f"transcript: cannot read screen: {exc}")
        return None
    width, height = _screen(elements)
    if not _open_description(device, elements, result):
        result.notes.append("transcript: description button not found")
        return None
    sleep(2)
    backs = 1
    try:
        transcript_btn = None
        for _ in range(5):
            elements = device.ui_elements()
            transcript_btn = find(elements, TRANSCRIPT_BUTTON)
            if transcript_btn:
                break
            device.swipe(width // 2, int(height * 0.8), width // 2, int(height * 0.4), 500)
            sleep(1)
        if transcript_btn is None:
            result.notes.append("transcript: no 'Show transcript' button (video may have no captions)")
            return None
        if not _tap(device, transcript_btn, result, "open transcript"):
            return None
        backs = 2
        sleep(3)

        # Only rows with their time ("1 minute, 9 seconds <text>") count: other
        # text on screen (an ad, the description) is never taken as transcript.
        timed: dict[int, str] = {}

        def read_page() -> int:
            new = 0
            for second, text in _transcript_rows(device.ui_elements()):
                if second not in timed:
                    timed[second] = text
                    new += 1
            return new

        read_page()
        for _ in range(pages):  # up, towards the start of the video
            device.swipe(width // 2, int(height * 0.45), width // 2, int(height * 0.85), 600)
            sleep(1)
            if read_page() == 0:
                break
        for _ in range(pages):  # then down, past where it opened
            device.swipe(width // 2, int(height * 0.85), width // 2, int(height * 0.45), 600)
            sleep(1)
            if read_page() == 0:
                break
        lines = [timed[t] for t in sorted(timed)]
        if len(lines) < 3:
            result.notes.append("transcript: panel opened but little text was readable")
            return None
        return "\n".join(lines)[:20_000]
    except NAV_ERRORS as exc:
        result.notes.append(f"transcript: {exc}")
        return None
    finally:
        _close_panels(device, result, sleep, backs)


def watch_and_capture(
    device: DeviceController,
    url: str,
    watch_seconds: int,
    frames: int,
    duration_seconds: int | None,
    *,
    navigate: bool = True,
    read_transcript: bool = True,
    open_from: tuple[str, str] | None = None,
    sleep=time.sleep,
    ads: AdPolicy | None = None,
    clock=time.monotonic,
    already_open: bool = False,
    keep_page: bool = False,
) -> WatchResult:
    """Play a video for a bounded research window, capture frames and
    (optionally) read the transcript panel. Playback is always stopped.

    The transcript is read early (after the first frame), while the watch
    page is in its normal state: near the end of a video the app shows end
    screens and the description cannot be opened. Reading it takes a few
    minutes of playback, which counts towards the window.

    already_open: the video is already playing (tapped from the suggestions),
    so nothing is opened. keep_page: pause at the end instead of closing the
    app, so the watch page and its suggestions stay on screen."""
    window = watch_seconds
    if duration_seconds:
        # Stop a few seconds before the end so autoplay never starts the next video.
        window = min(window, max(duration_seconds - 5, 5))
    frames = max(1, frames)
    lead_in = min(6, max(window // (frames + 1), 2))
    result = WatchResult()
    ads = ads if ads is not None else AdPolicy()

    # Preferred: arrive like a viewer, via the app's search results (query, title).
    opened = already_open or (
        bool(open_from) and navigate and open_from_search(device, open_from[0], open_from[1], result, sleep))
    if not opened:
        try:
            device.open_video(url)
        except DeviceError as exc:
            # The VIEW intent can fail if the app is not running yet: open it first.
            result.notes.append(f"open via intent failed ({exc}); launching app first")
            device.open_app(getattr(device, "youtube_package", None) or "com.google.android.youtube")
            sleep(3)
            device.open_video(url)
    try:
        sleep(lead_in)
        elapsed = lead_in
        if navigate:
            handle_interruptions(device, result, sleep, ads=ads)
        failures = 0
        transcript_pending = navigate and read_transcript
        for i in range(frames):
            try:
                result.frames.append(Frame(at_second=elapsed, jpeg=to_jpeg(device.screenshot())))
                failures = 0
            except DeviceError as exc:
                log.warning("frame %d capture failed: %s", i, exc)
                failures += 1
                if failures >= 2:
                    # The phone has gone away (e.g. stopped): do not sit out the window.
                    raise DeviceError(f"phone stopped responding while watching: {exc}") from exc
            if transcript_pending:
                if duration_seconds and duration_seconds - elapsed < TRANSCRIPT_MIN_LEFT_S:
                    transcript_pending = False
                    result.notes.append("transcript: too little of the video left to read it before the end")
                elif not _ad_on_screen(device):  # otherwise try again at the next frame
                    transcript_pending = False
                    started = clock()
                    result.transcript = read_transcript_panel(device, result, sleep)
                    elapsed += int(clock() - started)  # the video kept playing meanwhile
            if i < frames - 1:
                wait = max(1, (window - elapsed) // (frames - 1 - i))
                watch_wait(device, result, sleep, wait, navigate, ads)
                elapsed += wait
                if navigate:
                    handle_interruptions(device, result, sleep, ads=ads)  # mid-roll ads, pop-ups
        if window > elapsed:
            watch_wait(device, result, sleep, window - elapsed, navigate, ads)  # to the end of the window
            elapsed = window
        result.watched_seconds = elapsed
        if transcript_pending:
            result.notes.append("transcript: an ad was showing at every attempt")
    finally:
        if keep_page:
            device.pause_playback()
        else:
            device.stop_playback()
    return result


# ---------------------------------------------------------------- in-app search
SEARCH_BUTTON = r"^search$|^search youtube$"
# Result cards expose one content-desc such as
#   "<title> - 12 minutes, 4 seconds - Go to channel - <channel> - 2.1M views - 3 years ago - play video"
RESULT_DESC = re.compile(r" - .*\b(views?|watching)\b", re.IGNORECASE)
DURATION_PART = re.compile(r"^(\d+ (hours?|minutes?|seconds?),? ?)+$", re.IGNORECASE)


@dataclass
class AppSearchResult:
    rank: int
    title: str
    channel: str | None


@dataclass
class AppSearch:
    query: str
    results: list[AppSearchResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def parse_result_desc(desc: str) -> tuple[str, str | None] | None:
    """(title, channel) from a search-result card's content description."""
    if not RESULT_DESC.search(desc) or desc.lower().startswith(("ad ", "sponsored", "shorts")):
        return None
    parts = [p.strip() for p in desc.split(" - ")]
    # A title can itself contain " - ": it runs up to the video's length.
    cut = next((i for i, p in enumerate(parts[1:], 1) if DURATION_PART.match(p)), 1)
    title = " - ".join(parts[:cut])
    channel = None
    for i, part in enumerate(parts):
        low = part.lower()
        if low == "go to channel" and i + 1 < len(parts):
            channel = parts[i + 1]
            break
        if low.startswith("go to channel "):  # current app: "Go to channel <name>"
            channel = part[len("go to channel "):].strip() or None
            break
    if channel is None and len(parts) > 2 and DURATION_PART.match(parts[1]):
        channel = parts[2]
    return (title, channel) if len(title) >= 3 else None


def search_in_app(
    device: DeviceController,
    query: str,
    *,
    max_results: int = 20,
    pages: int = 3,
    sleep=time.sleep,
) -> AppSearch:
    """Open YouTube, type the query into the search box and read the results
    list (titles and channels, in the order the app shows them). Nothing is
    opened, liked or subscribed to; the app is closed afterwards."""
    out = AppSearch(query=query)
    nav = WatchResult()
    try:
        started = _start_search(device, query, nav, sleep)
        if started is None:
            out.notes.append("search button not found on the home screen")
            return out
        out.query, width, height = started
        seen: set[str] = set()
        for page in range(pages):
            new = 0
            dismiss_popups(device, nav, sleep)
            for el in device.ui_elements():
                parsed = parse_result_desc(el.desc)
                if not parsed or parsed[0].lower() in seen:
                    continue
                seen.add(parsed[0].lower())
                out.results.append(AppSearchResult(rank=len(out.results) + 1, title=parsed[0], channel=parsed[1]))
                new += 1
                if len(out.results) >= max_results:
                    return out
            if new == 0 and page > 0:
                break
            # Start above the bottom quarter: banners and the nav bar live there.
            device.swipe(width // 2, int(height * 0.7), width // 2, int(height * 0.25), 700)
            sleep(3)  # read at a person's pace
        if not out.results:
            out.notes.append("no result cards could be read")
        return out
    except NAV_ERRORS as exc:
        out.notes.append(f"in-app search: {exc}")
        return out
    finally:
        out.notes.extend(nav.notes)
        device.stop_playback()


def _start_search(device: DeviceController, query: str, nav: WatchResult, sleep) -> tuple[str, int, int] | None:
    """Open the app, tap the search icon, type and submit the query."""
    package = getattr(device, "youtube_package", None) or "com.google.android.youtube"
    device.open_app(package)
    sleep(4)
    handle_interruptions(device, nav, sleep, max_polls=2)
    elements = device.ui_elements()
    width, height = _screen(elements)
    button = find(elements, SEARCH_BUTTON)
    if button is None:
        return None
    device.tap(*button.center)
    sleep(2)
    typed = device.type_search(query)
    sleep(4)
    return typed, width, height


def open_from_search(device: DeviceController, query: str, title: str, result: WatchResult,
                     sleep=time.sleep, pages: int = 4) -> bool:
    """Search `query` in the app, scroll to the result titled `title` and tap
    it, the way a viewer arrives at a video. False (with a note) if it could
    not be found or tapped; the caller then opens the video directly."""
    wanted = normalize_title(title)
    try:
        started = _start_search(device, query, result, sleep)
        if started is None:
            result.notes.append("open from search: search button not found")
            return False
        _, width, height = started
        for _ in range(pages):
            dismiss_popups(device, result, sleep)
            card = _find_card(device.ui_elements(), wanted)
            if card is not None:
                # The list can move between reading the screen and tapping
                # (inline previews, banners); tap() reads the screen again,
                # so check that what was tapped is the wanted video.
                tapped = device.tap(*card.center)
                parsed = parse_result_desc(tapped.desc)
                if parsed and normalize_title(parsed[0]) == wanted:
                    result.opened_from_search = True
                    return True
                result.notes.append(f"open from search: the list moved, tapped {tapped.label[:60]!r}; going back")
                device.press_back()
                sleep(2)
                return False
            device.swipe(width // 2, int(height * 0.7), width // 2, int(height * 0.25), 700)
            sleep(3)
        result.notes.append("open from search: video not found in the app's results")
        return False
    except NAV_ERRORS as exc:
        result.notes.append(f"open from search: {exc}")
        return False


def _find_card(elements: list[UiElement], wanted: str) -> UiElement | None:
    for el in elements:
        parsed = parse_result_desc(el.desc)
        if parsed and normalize_title(parsed[0]) == wanted:
            return el
    return None


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


# ---------------------------------------------------------------- suggestions
SUGGESTION_VIEWS = re.compile(
    r"^([\d.,]+)\s*([KMB]|thousand|million|billion)?\s+views?$", re.IGNORECASE)
AGE_PART = re.compile(r"\b(second|minute|hour|day|week|month|year)s?\s+ago$", re.IGNORECASE)
DURATION_UNIT = re.compile(r"(\d+)\s+(hour|minute|second)s?", re.IGNORECASE)


@dataclass
class SuggestionCard:
    """A video card as the app shows it (title, channel, length, views, age).
    The app does not show the video's id."""

    rank: int
    title: str
    channel: str | None
    duration_seconds: int | None = None
    views: int | None = None
    age: str | None = None
    # Set when the card was read from a screenshot: the scroll page it was on
    # and the height of its title on screen.
    page: int | None = None
    y: int | None = None


def _views(text: str) -> int | None:
    m = SUGGESTION_VIEWS.match(text.strip())
    if not m:
        return None
    number = float(m.group(1).replace(",", ""))
    unit = (m.group(2) or "")[:1].upper()  # "thousand" -> K, "million" -> M, "billion" -> B
    unit = {"T": "K"}.get(unit, unit)
    return int(number * {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[unit])


def parse_card(desc: str, rank: int = 0) -> SuggestionCard | None:
    """A video card's content description, e.g.
    "<title> - 12 minutes, 4 seconds - Go to channel <name> - 2.1M views - 3 years ago - play video".
    Live streams (no length) and Shorts are not cards to watch."""
    parsed = parse_result_desc(desc)
    if parsed is None:
        return None
    card = SuggestionCard(rank=rank, title=parsed[0], channel=parsed[1])
    title_parts = card.title.count(" - ") + 1
    for part in (p.strip() for p in desc.split(" - ")[title_parts:]):
        if card.duration_seconds is None and DURATION_PART.match(part):
            mult = {"hour": 3600, "minute": 60, "second": 1}
            card.duration_seconds = sum(int(n) * mult[u.lower()] for n, u in DURATION_UNIT.findall(part))
        elif card.views is None and _views(part) is not None:
            card.views = _views(part)
        elif card.age is None and AGE_PART.search(part):
            card.age = part
    return card if card.duration_seconds else None


def _player_bottom(elements: list[UiElement]) -> int:
    player = next((e for e in elements if e.desc == "Video player" or e.resource_id.endswith("watch_player")), None)
    return player.bounds[3] if player else 0


PLAYING_LENGTH = re.compile(r"\bof ((?:\d+ (?:hours?|minutes?|seconds?),? ?)+)$", re.IGNORECASE)


def _playing_length(elements: list[UiElement]) -> int | None:
    """Length of the video in the player, from the seek bar's description
    ("0 minutes 21 seconds of 23 minutes 6 seconds")."""
    mult = {"hour": 3600, "minute": 60, "second": 1}
    for e in elements:
        m = PLAYING_LENGTH.search((e.desc or "").strip()) if "SeekBar" in e.class_name else None
        if m:
            return sum(int(n) * mult[u.lower()] for n, u in DURATION_UNIT.findall(m.group(1))) or None
    return None


def _same_title(seen_on_screen: str, wanted: str) -> bool:
    """Titles read from a screenshot can be cut off ('...') or vary slightly."""
    a = normalize_title(seen_on_screen.rstrip(".… "))
    b = normalize_title(wanted.rstrip(".… "))
    if not a or not b:
        return False
    return a == b or (min(len(a), len(b)) >= 15 and (a.startswith(b) or b.startswith(a)))


def _read_screen(device: DeviceController, reader, result: WatchResult) -> list | None:
    try:
        return list(reader(to_jpeg(device.screenshot())))
    except NAV_ERRORS:
        raise
    except Exception as exc:  # Claude unavailable, refusal, ...: keep the run going
        result.notes.append(f"suggestions: could not read the screen ({exc})")
        return None


def read_suggestions(device: DeviceController, result: WatchResult, sleep=time.sleep,
                     pages: int = 2, max_cards: int = 12, reader=None) -> list[SuggestionCard]:
    """Read the video cards YouTube suggests under the player on the current
    watch page, scrolling the list a little, then scroll back to the top so
    the page is as it was. Nothing is tapped.

    `reader` (screenshot JPEG -> cards with title, channel, duration_seconds,
    views, age and y_fraction) is used on a page whose cards expose no text."""
    cards: list[SuggestionCard] = []
    seen: set[str] = set()
    swipes = 0
    try:
        for page in range(pages + 1):
            dismiss_popups(device, result, sleep)
            elements = device.ui_elements()
            width, height = _screen(elements)
            top = _player_bottom(elements)
            found = 0
            for el in elements:
                if el.bounds[1] < top:
                    continue
                card = parse_card(el.desc, rank=len(cards) + 1)
                if card is None or normalize_title(card.title) in seen:
                    continue
                seen.add(normalize_title(card.title))
                cards.append(card)
                found += 1
            if not found and reader is not None and top > 0:
                shot = _read_screen(device, reader, result)
                if shot is None:
                    reader = None  # do not retry on every page
                for sc in shot or []:
                    title = (sc.title or "").strip()
                    y = int(sc.y_fraction * height)
                    if len(title) < 3 or y <= top or normalize_title(title) in seen:
                        continue
                    same = next((c for c in cards if _same_title(c.title, title)), None)
                    if same is not None:  # a title cut off at the screen edge, read again whole
                        if len(title) > len(same.title.rstrip(".… ")):
                            same.title, same.page, same.y = title, page, y
                            same.channel = same.channel or sc.channel
                            same.views, same.age = same.views or sc.views, same.age or sc.age
                        seen.add(normalize_title(title))
                        continue
                    seen.add(normalize_title(title))
                    cards.append(SuggestionCard(
                        rank=len(cards) + 1, title=title, channel=sc.channel, duration_seconds=sc.duration_seconds,
                        views=sc.views, age=sc.age, page=page, y=y))
            if len(cards) >= max_cards or page == pages:
                break
            # Scroll the list under the player (which stays at the top).
            device.swipe(width // 2, int(height * 0.85), width // 2, int(height * 0.5), 600)
            swipes += 1
            sleep(2)
    except NAV_ERRORS as exc:
        result.notes.append(f"suggestions: {exc}")
    finally:
        for _ in range(swipes):
            try:
                elements = device.ui_elements()
                width, height = _screen(elements)
                device.swipe(width // 2, int(height * 0.5), width // 2, int(height * 0.85), 600)
                sleep(1)
            except DeviceError:
                break
    return cards[:max_cards]


def on_watch_page(device: DeviceController) -> bool:
    """Whether a video page (the player) is on screen."""
    try:
        return _player_bottom(device.ui_elements()) > 0
    except DeviceError:
        return False


SAFE_TAP_BOTTOM = 0.8  # never tap a card whose middle is lower than this share of the screen


def tap_suggestion(device: DeviceController, title: str, result: WatchResult, sleep=time.sleep,
                   pages: int = 3, reader=None, ads: AdPolicy | None = None) -> bool:
    """Scroll to the suggested video titled `title` and tap it. The tap is
    checked: if the list moved and another video was opened, go back and
    report False."""
    wanted = normalize_title(title)
    nudges = 0
    start_length = None
    try:
        scrolls = 0
        while scrolls <= pages:
            elements = device.ui_elements()
            width, height = _screen(elements)
            top = _player_bottom(elements)
            if start_length is None:
                start_length = _playing_length(elements)
            card = next((e for e in elements if e.bounds[1] >= top
                         and (c := parse_card(e.desc)) is not None and normalize_title(c.title) == wanted), None)
            if card is not None and card.center[1] <= height * SAFE_TAP_BOTTOM:
                tapped = device.tap(*card.center)
                got = parse_result_desc(tapped.desc)
                if not (got and normalize_title(got[0]) == wanted):
                    result.notes.append(f"suggestion: the list moved, tapped {tapped.label[:60]!r}; going back")
                    device.press_back()
                    sleep(2)
                    return False
                sleep(3)
                if _player_bottom(device.ui_elements()) == 0:
                    result.notes.append(f"suggestion: tapped {title[:60]!r} but no video page opened")
                    return False
                return True
            if card is None and reader is not None and top > 0:
                # Cards without text: find this one on a screenshot and tap its title.
                shot = _read_screen(device, reader, result)
                if shot is None:
                    return False
                match = next((sc for sc in shot if _same_title(sc.title or "", title)), None)
                y = int(match.y_fraction * height) if match else None
                if y is not None and top + 40 < y <= height * SAFE_TAP_BOTTOM:
                    device.tap_seen(int(width * 0.45), y)
                    sleep(3)
                    after = device.ui_elements()
                    if _player_bottom(after) == 0:
                        result.notes.append(f"suggestion: tapped {title[:60]!r} but no video page opened")
                        return False
                    # The old page has a player too: check the length now playing,
                    # once any ad that plays first is over.
                    playing = _playing_length(after)
                    for _ in range(4):
                        if not (match.duration_seconds and playing) or abs(playing - match.duration_seconds) <= 3:
                            break
                        wait_out_ads(device, result, sleep, ads=ads, max_wait_s=90)
                        sleep(5)
                        playing = _playing_length(device.ui_elements())
                    if match.duration_seconds and playing and abs(playing - match.duration_seconds) > 3:
                        result.notes.append(f"suggestion: tapped {title[:60]!r} but a {playing}s video is playing, "
                                            f"not {match.duration_seconds}s")
                        if playing != start_length:  # another video opened: leave it
                            device.press_back()
                            sleep(2)
                        return False
                    return True
                if y is not None and y > top and nudges < 3:
                    nudges += 1
                    device.swipe(width // 2, int(height * 0.7), width // 2, int(height * 0.45), 600)
                    sleep(2)
                    continue
            if card is not None and nudges < 3:
                # Too close to the bottom edge: a tap there can land on the
                # phone's navigation bar. Bring the card up a little first.
                nudges += 1
                device.swipe(width // 2, int(height * 0.7), width // 2, int(height * 0.45), 600)
                sleep(2)
                continue
            device.swipe(width // 2, int(height * 0.85), width // 2, int(height * 0.5), 600)
            scrolls += 1
            sleep(2)
        result.notes.append("suggestion: card no longer on the page")
        return False
    except NAV_ERRORS as exc:
        result.notes.append(f"suggestion: {exc}")
        return False
