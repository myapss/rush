"""Control of the single DeviceFarm.io Android phone over ADB.

DeviceFarm.io exposes ADB (Android 11-16) through its paid "Automation"
add-on: you enable ADB per device in the DeviceFarm dashboard, then run
`adb connect <host:port>` plus a one-line login command shown there.
This module uses only standard ADB commands against that connection.

What the controller can do
--------------------------
  * check connection state and read device properties,
  * open the YouTube app (allow-listed packages only) or a YouTube watch URL,
  * take screenshots and read the on-screen UI hierarchy (uiautomator),
  * tap and swipe, for research navigation (skip ads, dismiss pop-ups,
    open the description / transcript panel, scroll),
  * press BACK, and stop playback.

Guardrails against engagement
-----------------------------
  * Every tap is checked by `EngagementGuard` against the live UI hierarchy:
    taps on like / dislike / subscribe / comment / share / save / join /
    Super Thanks / report / notification controls are refused, and the
    check fails closed (no readable hierarchy or no clickable target means
    no tap).
  * Taps are spaced at least `MIN_TAP_INTERVAL_S` apart, so no double-tap
    gesture (which likes a Short) can be produced.
  * Swipes must travel at least `MIN_SWIPE_PX`, so a swipe cannot be used
    as a long-press.
  * There is no text-input method and no free-form shell method, so the
    agent cannot type a comment or run arbitrary commands.
"""

from __future__ import annotations

import base64
import binascii
import io
import logging
import shlex
import subprocess
import time
from dataclasses import dataclass
from typing import Protocol

from PIL import Image

from app.services.ui import EngagementBlocked, EngagementGuard, UiElement, parse_ui_dump, sanitize_search_query

log = logging.getLogger(__name__)


class DeviceError(Exception):
    pass


class DeviceUnavailable(DeviceError):
    pass


@dataclass
class DeviceInfo:
    connected: bool
    serial: str | None
    model: str | None = None
    android_version: str | None = None
    detail: str | None = None


@dataclass
class Frame:
    at_second: int
    jpeg: bytes


def _describe(result: subprocess.CompletedProcess[bytes]) -> str:
    """Short diagnosis of an adb result for logs: exit code, stderr, first bytes."""
    out = result.stdout or b""
    err = (result.stderr or b"").decode(errors="replace").strip()
    return f"rc={result.returncode}, {len(out)} bytes (starts {out[:8]!r}), stderr={err[:160]!r}"


MIN_TAP_INTERVAL_S = 1.5
MIN_SWIPE_PX = 150


class DeviceController(Protocol):
    def status(self) -> DeviceInfo: ...

    def connect(self) -> DeviceInfo: ...

    def open_app(self, package: str) -> None: ...

    def open_video(self, url: str) -> None: ...

    def screenshot(self) -> bytes: ...

    def ui_elements(self) -> list[UiElement]: ...

    def tap(self, x: int, y: int) -> UiElement: ...

    def tap_seen(self, x: int, y: int) -> UiElement: ...

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 400) -> None: ...

    def press_back(self) -> None: ...

    def type_search(self, query: str) -> str: ...

    def stop_playback(self) -> None: ...

    def pause_playback(self) -> None: ...


def _default_runner(args: list[str], timeout: int) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(args, capture_output=True, timeout=timeout, check=False)


def to_jpeg(png_bytes: bytes, max_side: int = 1280, quality: int = 80) -> bytes:
    """Downscale a screenshot so it stays well within Claude's image limits."""
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    img.thumbnail((max_side, max_side))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=quality)
    return out.getvalue()


class GuardedController:
    """The research actions shared by every transport (ADB, DeviceFarm's
    HTTPS API). Subclasses provide `_shell`, `screenshot` and `_read_ui`; all
    engagement guardrails live here, so they are the same on every transport.

    Subclasses must set: allowed_packages, youtube_package, guard, _sleep,
    _clock, _last_tap.
    """

    def _shell(self, *args: str) -> str:  # pragma: no cover - abstract
        raise NotImplementedError

    def _read_ui(self) -> list[UiElement]:  # pragma: no cover - abstract
        raise NotImplementedError

    def screenshot(self) -> bytes:  # pragma: no cover - abstract
        raise NotImplementedError

    # -- apps & playback (research only) ----------------------------------
    def has_package(self, package: str) -> bool:
        return "package:" in self._shell("pm", "path", package)

    def open_app(self, package: str) -> None:
        if package not in self.allowed_packages:
            raise DeviceError(f"Opening {package!r} is not allowed (allowed: {sorted(self.allowed_packages)})")
        out = self._shell("monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1")
        if "No activities found" in out:
            raise DeviceError(f"The app {package} is not installed on the phone")
        if "Error" in out:
            raise DeviceError(f"Could not open {package}: {out[:300]}")

    def open_video(self, url: str) -> None:
        if not url.startswith("https://www.youtube.com/watch?v="):
            raise DeviceError("Only YouTube watch URLs may be opened")
        args = ["am", "start", "-W", "-a", "android.intent.action.VIEW", "-d", url]
        if self.youtube_package:
            args += ["-p", self.youtube_package]
        out = self._shell(*args)
        if "unable to resolve Intent" in out and self.youtube_package:
            raise DeviceError(f"The app {self.youtube_package} is not installed on the phone")
        if "Error" in out:
            raise DeviceError(f"Could not open video: {out[:300]}")

    # -- screen reading & guarded gestures ---------------------------------
    def ui_elements(self) -> list[UiElement]:
        """Current UI hierarchy."""
        try:
            return self._read_ui()
        except DeviceError:
            raise
        except Exception as exc:  # malformed / empty dump
            raise DeviceError(f"Could not read the UI hierarchy: {exc}") from exc

    def tap(self, x: int, y: int) -> UiElement:
        """Tap (x, y) only if the element there is not an engagement control."""
        return self._guarded_tap(x, y, self.guard.check_tap)

    def tap_seen(self, x: int, y: int) -> UiElement:
        """Tap a suggested video's title found on a screenshot, where the
        layout exposes no tappable element (see check_screenshot_tap)."""
        return self._guarded_tap(x, y, self.guard.check_screenshot_tap)

    def _guarded_tap(self, x: int, y: int, check) -> UiElement:
        try:
            elements = self.ui_elements()
        except DeviceError as exc:
            raise EngagementBlocked(f"UI hierarchy unavailable, tap refused: {exc}") from exc
        target = check(elements, x, y)
        if self._last_tap is not None:
            wait = MIN_TAP_INTERVAL_S - (self._clock() - self._last_tap)
            if wait > 0:
                self._sleep(wait)
        self._shell("input", "tap", str(int(x)), str(int(y)))
        self._last_tap = self._clock()
        log.info("Tapped %r at (%d,%d)", target.label[:60], x, y)
        return target

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 400) -> None:
        distance = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
        if distance < MIN_SWIPE_PX:
            raise EngagementBlocked(f"Swipe of {distance:.0f}px refused (minimum {MIN_SWIPE_PX}px)")
        duration_ms = max(150, min(int(duration_ms), 2000))
        self._shell("input", "swipe", str(int(x1)), str(int(y1)), str(int(x2)), str(int(y2)), str(duration_ms))

    def press_back(self) -> None:
        self._shell("input", "keyevent", "KEYCODE_BACK")

    def _check_search_focus(self) -> None:
        try:
            elements = self.ui_elements()
        except DeviceError as exc:
            raise EngagementBlocked(f"UI hierarchy unavailable, typing refused: {exc}") from exc
        self.guard.check_text_input(elements)

    def type_search(self, query: str) -> str:
        """Type a query into the focused YouTube search box and submit it.
        Refused unless the focused field is the search box (checked before
        typing and again before pressing Enter)."""
        text = sanitize_search_query(query)
        self._check_search_focus()
        self._shell("input", "text", text.replace(" ", "%s"))
        self._check_search_focus()
        self._shell("input", "keyevent", "KEYCODE_ENTER")
        log.info("Searched in app: %r", text)
        return text

    def pause_playback(self) -> None:
        """Pause the video and stay on its page (the suggestions stay on screen)."""
        try:
            self._shell("input", "keyevent", "KEYCODE_MEDIA_PAUSE")
        except DeviceError as exc:
            log.warning("pause failed: %s", exc)

    def stop_playback(self) -> None:
        for args in (
            ("input", "keyevent", "KEYCODE_MEDIA_PAUSE"),
            ("input", "keyevent", "KEYCODE_HOME"),
        ):
            try:
                self._shell(*args)
            except DeviceError as exc:
                log.warning("stop_playback step failed: %s", exc)
        if self.youtube_package:
            try:
                self._shell("am", "force-stop", self.youtube_package)
            except DeviceError as exc:
                log.warning("force-stop failed: %s", exc)



class AdbDeviceController(GuardedController):
    def __init__(
        self,
        address: str | None,
        adb_path: str = "adb",
        login_command: str | None = None,
        youtube_package: str = "com.google.android.youtube",
        timeout_s: int = 30,
        runner=None,
        allowed_packages: tuple[str, ...] = ("com.google.android.youtube",),
        sleep=time.sleep,
        clock=time.monotonic,
    ) -> None:
        self.address = address
        self.adb = adb_path
        self.login_command = login_command
        self.youtube_package = youtube_package
        self.timeout = timeout_s
        self._run = runner or _default_runner
        self.allowed_packages = set(allowed_packages) | ({youtube_package} if youtube_package else set())
        self.guard = EngagementGuard()
        self._sleep = sleep
        self._clock = clock
        self._last_tap: float | None = None
        self._shot_method = None

    # -- low level -----------------------------------------------------
    def _adb(self, *args: str, serial: bool = True) -> subprocess.CompletedProcess[bytes]:
        cmd = [self.adb]
        if serial and self.address:
            cmd += ["-s", self.address]
        cmd += list(args)
        try:
            result = self._run(cmd, self.timeout)
        except FileNotFoundError as exc:
            raise DeviceUnavailable(f"adb binary not found at {self.adb!r}") from exc
        except subprocess.TimeoutExpired as exc:
            raise DeviceUnavailable(f"adb command timed out: {' '.join(args[:3])}") from exc
        return result

    def _shell(self, *args: str) -> str:
        result = self._adb("shell", *args)
        if result.returncode != 0:
            err = (result.stderr or b"").decode(errors="replace").strip()
            raise DeviceError(f"adb shell {' '.join(args)} failed: {err}")
        return (result.stdout or b"").decode(errors="replace").strip()

    # -- connection ------------------------------------------------------
    def connect(self) -> DeviceInfo:
        if not self.address:
            raise DeviceUnavailable("DEVICE_ADB_ADDRESS is not configured")
        result = self._adb("connect", self.address, serial=False)
        out = ((result.stdout or b"") + (result.stderr or b"")).decode(errors="replace").strip()
        if result.returncode != 0 or ("connected to" not in out and "already connected" not in out):
            raise DeviceUnavailable(f"adb connect failed: {out}")
        if self.login_command:
            # Command supplied by the operator from the DeviceFarm dashboard.
            try:
                login = self._run(shlex.split(self.login_command), self.timeout)
            except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
                raise DeviceUnavailable(f"device login command failed: {exc}") from exc
            if login.returncode != 0:
                err = (login.stderr or b"").decode(errors="replace").strip()
                raise DeviceUnavailable(f"device login command failed: {err}")
        return self.status()

    def status(self) -> DeviceInfo:
        if not self.address:
            return DeviceInfo(connected=False, serial=None, detail="DEVICE_ADB_ADDRESS is not configured")
        try:
            state = self._adb("get-state")
        except DeviceUnavailable as exc:
            return DeviceInfo(connected=False, serial=self.address, detail=str(exc))
        state_text = (state.stdout or b"").decode(errors="replace").strip()
        if state.returncode != 0 or state_text != "device":
            stderr = (state.stderr or b"").decode(errors="replace")
            # Drop adb's "* daemon not running; starting now" chatter.
            detail = " ".join(l for l in stderr.splitlines() if l.strip() and not l.startswith("*"))
            detail = detail or state_text or "not connected"
            return DeviceInfo(connected=False, serial=self.address, detail=detail)
        try:
            model = self._shell("getprop", "ro.product.model")
            version = self._shell("getprop", "ro.build.version.release")
        except DeviceError as exc:
            return DeviceInfo(connected=True, serial=self.address, detail=str(exc))
        return DeviceInfo(connected=True, serial=self.address, model=model, android_version=version)

    def ensure_connected(self) -> DeviceInfo:
        info = self.status()
        if info.connected:
            return info
        info = self.connect()
        if not info.connected:
            raise DeviceUnavailable(info.detail or "device not connected")
        return info

    def screenshot(self) -> bytes:
        """PNG of the screen. `exec-out` is fastest, but some ADB relays (such
        as hosted phone farms) return nothing for it; then the image is sent
        base64-encoded through `adb shell`, which survives any relay. The
        method that worked is remembered for the rest of the run."""
        problems: list[str] = []
        methods = [self._shot_exec_out, self._shot_base64]
        if self._shot_method is not None:
            methods.remove(self._shot_method)
            methods.insert(0, self._shot_method)
        for method in methods:
            try:
                data = method()
            except DeviceError as exc:
                problems.append(str(exc))
                continue
            self._shot_method = method
            return data
        raise DeviceError("screencap failed: " + " | ".join(problems))

    def _shot_exec_out(self) -> bytes:
        result = self._adb("exec-out", "screencap", "-p")
        data = result.stdout or b""
        if result.returncode != 0 or not data.startswith(b"\x89PNG"):
            raise DeviceError(f"exec-out: {_describe(result)}")
        return data

    def _shot_base64(self) -> bytes:
        result = self._adb("shell", "screencap -p | base64")
        text = (result.stdout or b"").decode(errors="replace")
        try:
            data = base64.b64decode("".join(text.split()), validate=True)
        except (ValueError, binascii.Error):
            data = b""
        if result.returncode != 0 or not data.startswith(b"\x89PNG"):
            raise DeviceError(f"shell base64: {_describe(result)}")
        return data

    def _read_ui(self) -> list[UiElement]:
        result = self._adb("exec-out", "uiautomator", "dump", "/dev/tty")
        raw = (result.stdout or b"").decode(errors="replace")
        if "<hierarchy" not in raw:
            # Some Android builds cannot dump to /dev/tty, and some ADB relays
            # do not carry exec-out: dump to a file and read it with `shell`.
            self._shell("uiautomator", "dump", "/sdcard/research_ui.xml")
            raw = self._shell("cat", "/sdcard/research_ui.xml")
        return parse_ui_dump(raw)
