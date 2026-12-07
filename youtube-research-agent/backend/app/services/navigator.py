"""Research navigation in the YouTube Android app.

Uses the device's guarded tap/swipe to:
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

POPUP_BUTTONS = r"^(no thanks|not now|dismiss|close|maybe later|got it|skip trial|cancel)$"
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
    popups_dismissed: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def watched_seconds(self) -> int:
        return self.frames[-1].at_second if self.frames else 0

    def summary(self) -> str:
        parts = [f"{len(self.frames)} frames"]
        if self.ads_skipped:
            parts.append(f"{self.ads_skipped} ad(s) skipped")
        if self.popups_dismissed:
            parts.append(f"{self.popups_dismissed} pop-up(s) dismissed")
        parts.append("transcript read" if self.transcript else "no transcript")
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


def handle_interruptions(device: DeviceController, result: WatchResult, sleep, max_polls: int = 6) -> int:
    """Skip skippable ads and dismiss pop-ups. Returns seconds spent waiting."""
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
        skip = find(elements, SKIP_AD)
        if skip and _tap(device, skip, result, "skip ad"):
            result.ads_skipped += 1
            sleep(2)
            continue
        ad_showing = any(AD_SHOWING.search(e.text) or AD_SHOWING.search(e.desc) for e in elements)
        if not ad_showing:
            return waited
        sleep(5)  # unskippable ad, or the skip button has not appeared yet
        waited += 5
    result.notes.append("an ad was still showing after waiting")
    return waited


def read_transcript_panel(device: DeviceController, result: WatchResult, sleep, pages: int = 6) -> str | None:
    """Open description -> Show transcript, and read the transcript text."""
    try:
        elements = device.ui_elements()
    except DeviceError as exc:
        result.notes.append(f"transcript: cannot read screen: {exc}")
        return None
    width, height = _screen(elements)
    button = find(elements, DESCRIPTION_BUTTON)
    if button is None or not _tap(device, button, result, "open description"):
        result.notes.append("transcript: description button not found")
        return None
    sleep(2)
    backs = 1
    try:
        transcript_btn = None
        for _ in range(4):
            elements = device.ui_elements()
            transcript_btn = find(elements, TRANSCRIPT_BUTTON)
            if transcript_btn:
                break
            device.swipe(width // 2, int(height * 0.8), width // 2, int(height * 0.4), 500)
            sleep(1)
        if transcript_btn is None:
            result.notes.append("transcript: no 'Show transcript' button (video may have no captions)")
            return None
        baseline = {e.text.strip() for e in elements if e.text.strip()}
        if not _tap(device, transcript_btn, result, "open transcript"):
            return None
        backs = 2
        sleep(2)
        lines: list[str] = []
        seen = set(baseline)
        for _ in range(pages):
            new = 0
            for el in device.ui_elements():
                text = el.text.strip()
                if len(text) < 2 or TIMESTAMP.match(text) or PANEL_CHROME.match(text) or text in seen:
                    continue
                seen.add(text)
                lines.append(text)
                new += 1
            if new == 0:
                break
            device.swipe(width // 2, int(height * 0.85), width // 2, int(height * 0.45), 600)
            sleep(1)
        if len(lines) < 3:
            result.notes.append("transcript: panel opened but little text was readable")
            return None
        return "\n".join(lines)[:20_000]
    except NAV_ERRORS as exc:
        result.notes.append(f"transcript: {exc}")
        return None
    finally:
        for _ in range(backs):
            try:
                device.press_back()
                sleep(1)
            except DeviceError:
                pass


def watch_and_capture(
    device: DeviceController,
    url: str,
    watch_seconds: int,
    frames: int,
    duration_seconds: int | None,
    *,
    navigate: bool = True,
    read_transcript: bool = True,
    sleep=time.sleep,
) -> WatchResult:
    """Play a video for a bounded research window, capture frames and
    (optionally) read the transcript panel. Playback is always stopped."""
    window = watch_seconds
    if duration_seconds:
        window = min(window, max(duration_seconds - 2, 5))
    frames = max(1, frames)
    lead_in = min(6, max(window // (frames + 1), 2))
    interval = max((window - lead_in) // frames, 1)
    result = WatchResult()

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
            handle_interruptions(device, result, sleep)
        for i in range(frames):
            try:
                result.frames.append(Frame(at_second=elapsed, jpeg=to_jpeg(device.screenshot())))
            except DeviceError as exc:
                log.warning("frame %d capture failed: %s", i, exc)
            if i < frames - 1:
                sleep(interval)
                elapsed += interval
        if navigate and read_transcript:
            result.transcript = read_transcript_panel(device, result, sleep)
    finally:
        device.stop_playback()
    return result
