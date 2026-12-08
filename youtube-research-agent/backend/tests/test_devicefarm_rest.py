"""DeviceFarm HTTPS transport and the ADB-first fallback."""

import json

import httpx
import pytest

from app.services.device import DeviceError, DeviceInfo, DeviceUnavailable
from app.services.devicefarm import DeviceFarmPhone, DeviceFarmRestController, FallbackDeviceController
from app.services.ui import EngagementBlocked

PID = "p1"
PNG = b"\x89PNG\r\n\x1a\nfake"

SCREEN = """<?xml version='1.0' encoding='UTF-8'?><hierarchy rotation="0">
<node text="" resource-id="" class="android.widget.FrameLayout" package="com.google.android.youtube" content-desc="" clickable="false" focused="false" bounds="[0,0][1080,2400]">
<node text="Skip ad" resource-id="" class="android.widget.Button" package="com.google.android.youtube" content-desc="" clickable="true" focused="false" bounds="[800,600][1060,700]" />
<node text="" resource-id="" class="android.widget.Button" package="com.google.android.youtube" content-desc="like this video along with 1K other people" clickable="true" focused="false" bounds="[0,900][300,1000]" />
<node text="" resource-id="com.google.android.youtube:id/search_edit_text" class="android.widget.EditText" package="com.google.android.youtube" content-desc="" clickable="true" focused="true" bounds="[100,100][900,200]" />
</node></hierarchy>"""


class Farm:
    def __init__(self, ui_format="xml", status="running"):
        self.ui_format = ui_format
        self.status = status
        self.commands: list[str] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/shots/1.png":
            return httpx.Response(200, content=PNG)
        path = path.removeprefix(f"/api/v1/phones/{PID}")
        body = json.loads(req.content) if req.content else {}
        ok = lambda data: httpx.Response(200, json={"data": data, "error": None})  # noqa: E731
        if path == "":
            return ok({"id": PID, "status": self.status, "brand": "Redmi", "model": "X", "android": "Android 14"})
        if path == "/shell":
            self.commands.append(body["cmd"])
            return ok({"ok": True, "output": ""})
        if path == "/screenshot":
            return ok({"url": "https://devicefarm.io/shots/1.png", "kept_on_device": False})
        if path == "/ui-dump":
            assert req.url.params.get("format") == "xml"
            if self.ui_format == "xml":
                return ok({"xml": SCREEN})
            return ok({"elements": [{"text": "", "desc": "", "resource_id": "com.google.android.youtube:id/search_edit_text",
                                     "class": "android.widget.EditText", "package": "com.google.android.youtube",
                                     "clickable": True, "bounds": [100, 100, 900, 200], "center": [500, 150]}]})
        return httpx.Response(404, json={"data": None, "error": {"code": "not_found", "message": path}})


def rest(farm: Farm) -> DeviceFarmRestController:
    phone = DeviceFarmPhone("k", PID, http=httpx.Client(transport=httpx.MockTransport(farm.handler)),
                            sleep=lambda s: None)
    return DeviceFarmRestController(phone, sleep=lambda s: None)


def test_status_and_screenshot_over_https():
    farm = Farm()
    dev = rest(farm)
    info = dev.ensure_connected()
    assert info.connected and info.model == "Redmi X" and info.android_version == "14"
    assert dev.screenshot() == PNG


def test_tap_uses_the_same_engagement_guard():
    farm = Farm()
    dev = rest(farm)
    dev.tap(900, 650)  # Skip ad
    assert farm.commands == ["input tap 900 650"]
    with pytest.raises(EngagementBlocked):
        dev.tap(150, 950)  # Like
    assert len(farm.commands) == 1


def test_search_typing_needs_focus_and_is_quoted():
    farm = Farm()
    rest(farm).type_search("best budget mics; rm -rf /")
    assert farm.commands[0].startswith("input text ")
    assert ";" not in farm.commands[0] and "rm" in farm.commands[0]  # sanitized, then shell-quoted
    assert farm.commands[-1] == "input keyevent KEYCODE_ENTER"


def test_typing_refused_without_focus_information():
    farm = Farm(ui_format="elements")
    with pytest.raises(EngagementBlocked):
        rest(farm).type_search("mics")
    assert farm.commands == []


def test_open_video_only_youtube_urls():
    farm = Farm()
    dev = rest(farm)
    dev.open_video("https://www.youtube.com/watch?v=abc")
    assert "android.intent.action.VIEW" in farm.commands[0]
    with pytest.raises(DeviceError):
        dev.open_video("https://evil.example/x")


def test_stopped_phone_is_unavailable():
    with pytest.raises(DeviceUnavailable):
        rest(Farm(status="stopped")).ensure_connected()


class BrokenAdb:
    def ensure_connected(self):
        raise DeviceUnavailable("adb connect failed: connection refused")

    def screenshot(self):  # pragma: no cover - must not be reached
        raise AssertionError("ADB used after switching")


class GoodAdb:
    def ensure_connected(self):
        return DeviceInfo(connected=True, serial="1.2.3.4:5")

    def screenshot(self):
        return b"adb"


def test_falls_back_to_https_when_adb_fails():
    reasons = []
    dev = FallbackDeviceController(BrokenAdb(), rest(Farm()), on_switch=reasons.append)
    assert dev.ensure_connected().detail == "via DeviceFarm HTTPS API"
    assert dev.screenshot() == PNG
    assert "connection refused" in reasons[0]


def test_adb_is_used_when_it_works():
    dev = FallbackDeviceController(GoodAdb(), rest(Farm()))
    dev.ensure_connected()
    assert dev.screenshot() == b"adb"


def test_no_adb_address_uses_https():
    dev = FallbackDeviceController(None, rest(Farm()))
    assert dev.ensure_connected().connected


class AdbNoShots(GoodAdb):
    def screenshot(self):
        raise DeviceError("screencap failed: exec-out: rc=0, 0 bytes")


def test_https_screenshots_when_adb_cannot_capture():
    notes = []
    dev = FallbackDeviceController(AdbNoShots(), rest(Farm()), on_switch=notes.append)
    dev.ensure_connected()
    assert dev.screenshot() == PNG
    assert dev.screenshot() == PNG
    assert len(notes) == 1 and "screenshots only" in notes[0]
