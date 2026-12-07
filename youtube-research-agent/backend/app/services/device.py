"""Control of the single DeviceFarm.io Android phone over ADB.

DeviceFarm.io exposes ADB (Android 11-16) through its paid "Automation"
add-on: you enable ADB per device in the DeviceFarm dashboard, then run
`adb connect <host:port>` plus a one-line login command shown there.
This module uses only standard ADB commands against that connection.

Deliberately restricted command surface
---------------------------------------
The controller can ONLY:
  * check connection state and read device properties,
  * open a YouTube watch URL with an Android VIEW intent,
  * take screenshots (for Claude to read on-screen content),
  * stop playback (pause key, HOME key, force-stop the YouTube app).

It has no tap, swipe, text-input or arbitrary-shell method. That makes
liking, subscribing, commenting or any other engagement action impossible
from this codebase, by construction.
"""

from __future__ import annotations

import io
import logging
import shlex
import subprocess
import time
from dataclasses import dataclass
from typing import Protocol

from PIL import Image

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


class DeviceController(Protocol):
    def status(self) -> DeviceInfo: ...

    def connect(self) -> DeviceInfo: ...

    def open_video(self, url: str) -> None: ...

    def screenshot(self) -> bytes: ...

    def stop_playback(self) -> None: ...


def _default_runner(args: list[str], timeout: int) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(args, capture_output=True, timeout=timeout, check=False)


def to_jpeg(png_bytes: bytes, max_side: int = 1280, quality: int = 80) -> bytes:
    """Downscale a screenshot so it stays well within Claude's image limits."""
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    img.thumbnail((max_side, max_side))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=quality)
    return out.getvalue()


class AdbDeviceController:
    def __init__(
        self,
        address: str | None,
        adb_path: str = "adb",
        login_command: str | None = None,
        youtube_package: str = "com.google.android.youtube",
        timeout_s: int = 30,
        runner=None,
    ) -> None:
        self.address = address
        self.adb = adb_path
        self.login_command = login_command
        self.youtube_package = youtube_package
        self.timeout = timeout_s
        self._run = runner or _default_runner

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

    # -- playback (research only) ---------------------------------------
    def open_video(self, url: str) -> None:
        if not url.startswith("https://www.youtube.com/watch?v="):
            raise DeviceError("Only YouTube watch URLs may be opened")
        args = ["am", "start", "-W", "-a", "android.intent.action.VIEW", "-d", url]
        if self.youtube_package:
            args += ["-p", self.youtube_package]
        out = self._shell(*args)
        if "Error" in out:
            raise DeviceError(f"Could not open video: {out}")

    def screenshot(self) -> bytes:
        result = self._adb("exec-out", "screencap", "-p")
        data = result.stdout or b""
        if result.returncode != 0 or not data.startswith(b"\x89PNG"):
            raise DeviceError("screencap failed or returned no PNG data")
        return data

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


def watch_and_capture(
    device: DeviceController,
    url: str,
    watch_seconds: int,
    frames: int,
    duration_seconds: int | None,
    sleep=time.sleep,
) -> list[Frame]:
    """Play a video on the device for a bounded research window and capture frames.

    The window is short and bounded (watch_seconds) and playback is always
    stopped afterwards. This is for reading the content, not for generating
    watch time.
    """
    window = watch_seconds
    if duration_seconds:
        window = min(window, max(duration_seconds - 2, 5))
    frames = max(1, frames)
    # Give the player a few seconds to load before the first capture.
    lead_in = min(6, max(window // (frames + 1), 2))
    interval = max((window - lead_in) // frames, 1)
    captured: list[Frame] = []
    device.open_video(url)
    try:
        elapsed = 0
        sleep(lead_in)
        elapsed += lead_in
        for i in range(frames):
            try:
                captured.append(Frame(at_second=elapsed, jpeg=to_jpeg(device.screenshot())))
            except DeviceError as exc:
                log.warning("frame %d capture failed: %s", i, exc)
            if i < frames - 1:
                sleep(interval)
                elapsed += interval
    finally:
        device.stop_playback()
    return captured
