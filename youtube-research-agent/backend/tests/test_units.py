import json
import subprocess
from datetime import datetime, timezone

import httpx
import pytest

from app.models import AgentSettings
from app.agent.schedule import DailyUsage, can_discover, limit_reached, within_operating_hours
from app.services.device import AdbDeviceController, DeviceError, DeviceUnavailable
from app.services.navigator import watch_and_capture
from app.services.youtube import (
    YouTubeDataAPI,
    YouTubeQuotaExceeded,
    extract_video_id,
    parse_video_item,
)
from tests.fakes import PNG, FakeDevice


# ---------------------------------------------------------------- YouTube
@pytest.mark.parametrize(
    "value",
    [
        "dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10s",
        "https://youtu.be/dQw4w9WgXcQ?si=abc",
        "https://www.youtube.com/shorts/dQw4w9WgXcQ",
        "https://m.youtube.com/watch?feature=share&v=dQw4w9WgXcQ",
        "https://www.youtube.com/embed/dQw4w9WgXcQ",
    ],
)
def test_extract_video_id(value):
    assert extract_video_id(value) == "dQw4w9WgXcQ"


def test_extract_video_id_rejects_garbage():
    with pytest.raises(ValueError):
        extract_video_id("https://example.com/watch")


def test_parse_video_item_handles_hidden_stats():
    item = {
        "id": "abcdefghijk",
        "snippet": {"title": "T", "channelTitle": "C", "publishedAt": "2026-01-02T03:04:05Z",
                    "thumbnails": {"high": {"url": "http://t"}}},
        "contentDetails": {"duration": "PT1H2M3S"},
        "statistics": {"viewCount": "42"},
    }
    v = parse_video_item(item)
    assert v.duration_seconds == 3723
    assert v.view_count == 42 and v.like_count is None and v.comment_count is None
    assert v.published_at == datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert v.url == "https://www.youtube.com/watch?v=abcdefghijk"


def _api(handler):
    return YouTubeDataAPI("KEY", http=httpx.Client(transport=httpx.MockTransport(handler)), max_attempts=3)


def test_youtube_search_params_and_quota_accounting(monkeypatch):
    seen = {}

    def handler(request: httpx.Request):
        seen.update(dict(request.url.params))
        seen["api_key_header"] = request.headers.get("x-goog-api-key")
        assert request.url.path == "/youtube/v3/search"
        return httpx.Response(200, json={"items": [{"id": {"videoId": "aaaaaaaaaaa"}}, {"id": {"channelId": "x"}}]})

    api = _api(handler)
    ids = api.search("sourdough", 15, order="date", published_after=datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert ids == ["aaaaaaaaaaa"]
    assert seen["type"] == "video" and seen["q"] == "sourdough" and seen["order"] == "date"
    assert seen["publishedAfter"] == "2026-01-01T00:00:00Z" and seen["api_key_header"] == "KEY"
    assert "key" not in seen  # never in the URL
    assert api.units_used == 100


def test_youtube_quota_exceeded_raises():
    def handler(request):
        return httpx.Response(403, json={"error": {"errors": [{"reason": "quotaExceeded"}]}})

    with pytest.raises(YouTubeQuotaExceeded):
        _api(handler).search("q", 5)


def test_youtube_retries_transient_errors(monkeypatch):
    monkeypatch.setattr("app.services.youtube.time.sleep", lambda s: None)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"items": []})

    assert _api(handler).get_videos(["aaaaaaaaaaa"]) == []
    assert calls["n"] == 3


# ---------------------------------------------------------------- Device
class Runner:
    def __init__(self, responses=None):
        self.calls: list[list[str]] = []
        self.responses = responses or {}

    def __call__(self, args, timeout):
        self.calls.append(args)
        key = " ".join(args)
        for pattern, (code, out) in self.responses.items():
            if pattern in key:
                return subprocess.CompletedProcess(args, code, out, b"")
        return subprocess.CompletedProcess(args, 0, b"", b"")


def test_adb_status_and_commands():
    runner = Runner({
        "get-state": (0, b"device\n"),
        "ro.product.model": (0, b"Pixel 8\n"),
        "ro.build.version.release": (0, b"14\n"),
        "screencap": (0, PNG),
    })
    dev = AdbDeviceController("10.0.0.5:5555", runner=runner)
    info = dev.status()
    assert info.connected and info.model == "Pixel 8" and info.android_version == "14"
    dev.open_video("https://www.youtube.com/watch?v=abcdefghijk")
    assert runner.calls[-1] == [
        "adb", "-s", "10.0.0.5:5555", "shell", "am", "start", "-W", "-a", "android.intent.action.VIEW",
        "-d", "https://www.youtube.com/watch?v=abcdefghijk", "-p", "com.google.android.youtube",
    ]
    assert dev.screenshot().startswith(b"\x89PNG")
    dev.stop_playback()
    assert ["adb", "-s", "10.0.0.5:5555", "shell", "am", "force-stop", "com.google.android.youtube"] in runner.calls


def test_adb_only_opens_youtube_watch_urls():
    dev = AdbDeviceController("h:1", runner=Runner())
    with pytest.raises(DeviceError):
        dev.open_video("https://evil.example/watch?v=abcdefghijk")


def test_adb_controller_has_no_text_input_or_free_shell():
    """Gestures exist (guarded); typing and arbitrary shell commands do not."""
    public = {name for name in dir(AdbDeviceController) if not name.startswith("_")}
    assert public == {
        "connect", "status", "ensure_connected", "open_app", "open_video", "screenshot",
        "ui_elements", "tap", "tap_seen", "swipe", "press_back", "stop_playback", "type_search",
        "has_package",  # read-only: pm path <package>
        "pause_playback",
    }


def test_adb_connect_failure_and_login_command():
    runner = Runner({"connect": (1, b"failed to connect")})
    with pytest.raises(DeviceUnavailable):
        AdbDeviceController("h:1", runner=runner).connect()
    runner = Runner({"connect": (0, b"connected to h:1"), "get-state": (0, b"device")})
    AdbDeviceController("h:1", runner=runner, login_command="adb -s h:1 shell echo ok").connect()
    assert ["adb", "-s", "h:1", "shell", "echo", "ok"] in runner.calls


def test_adb_not_configured():
    info = AdbDeviceController(None, runner=Runner()).status()
    assert not info.connected and "not configured" in info.detail


def test_watch_and_capture_bounds_and_always_stops():
    dev = FakeDevice()
    res = watch_and_capture(dev, "https://www.youtube.com/watch?v=abcdefghijk", 90, 4, 600,
                            read_transcript=False, sleep=lambda s: None)
    assert len(res.frames) == 4 and res.frames[-1].at_second <= 90
    assert res.frames[0].jpeg[:2] == b"\xff\xd8"  # converted to JPEG
    assert dev.log[-1] == "stop"
    # Short video: window shrinks to the video length
    res = watch_and_capture(dev, "https://www.youtube.com/watch?v=abcdefghijk", 90, 3, 20,
                            navigate=False, sleep=lambda s: None)
    assert res.frames[-1].at_second <= 20

    class Boom(FakeDevice):
        def screenshot(self):
            raise RuntimeError("boom")

    b = Boom()
    with pytest.raises(RuntimeError):
        watch_and_capture(b, "https://www.youtube.com/watch?v=abcdefghijk", 30, 2, None, sleep=lambda s: None)
    assert b.log[-1] == "stop"


# ---------------------------------------------------------------- Schedule
def _settings(**kw):
    base = dict(timezone="UTC", operating_start_hour=8, operating_end_hour=22, operating_days=list(range(7)),
                daily_session_limit=10, daily_discovery_limit=100, daily_analysis_limit=20,
                daily_youtube_quota_units=1000)
    base.update(kw)
    return AgentSettings(**base)


def test_operating_hours():
    s = _settings()
    wed = datetime(2026, 12, 2, 10, tzinfo=timezone.utc)
    assert within_operating_hours(s, wed)
    assert not within_operating_hours(s, wed.replace(hour=22))
    assert not within_operating_hours(_settings(operating_days=[0, 1]), wed)
    night = _settings(operating_start_hour=22, operating_end_hour=6)
    assert within_operating_hours(night, wed.replace(hour=23))
    assert within_operating_hours(night, wed.replace(hour=3))
    assert not within_operating_hours(night, wed.replace(hour=12))
    assert within_operating_hours(_settings(operating_start_hour=0, operating_end_hour=0), wed)
    # 10:00 UTC is 05:00 in New York
    assert not within_operating_hours(_settings(timezone="America/New_York"), wed)


def test_limits():
    s = _settings()
    ok = DailyUsage(sessions=1, discovered=10, analysed=5, watched=1, youtube_units=200)
    assert limit_reached(ok, s, 0) is None
    assert "session" in limit_reached(DailyUsage(10, 0, 0, 0, 0), s, 5)
    assert "analysis" in limit_reached(DailyUsage(1, 0, 20, 0, 0), s, 5)
    no_quota = DailyUsage(1, 10, 0, 0, 950)
    assert not can_discover(no_quota, s)
    assert limit_reached(no_quota, s, pending_candidates=3) is None  # backlog still analysable
    assert limit_reached(no_quota, s, pending_candidates=0) is not None


# ---------------------------------------------------------------- Claude request shape
def test_claude_request_shape_and_refusal(monkeypatch):
    import anthropic
    import httpx2

    from app.services.claude import ClaudeRefusal, ClaudeResearchBrain, VideoForReview

    captured = {}
    reply = {"stop_reason": "end_turn"}

    def handler(request: httpx2.Request):
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        text = json.dumps({
            "niche": "n", "summary": "s", "subtopics": [], "keywords": [], "target_audience": "a",
            "content_format": "tutorial", "what_makes_it_valuable": "v", "search_queries": ["q1"],
        })
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": text}],
            "stop_reason": reply["stop_reason"], "stop_sequence": None,
            "stop_details": {"type": "refusal", "category": "cyber", "explanation": "x"}
            if reply["stop_reason"] == "refusal" else None,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        })

    client = anthropic.Anthropic(api_key="test", http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    brain = ClaudeResearchBrain(client=client)
    video = VideoForReview("abcdefghijk", "Title", "Chan", "Desc", [], None, 60, 1, 1, 1)
    result = brain.analyse_sample(video, "niche", ["kw"])
    assert result.search_queries == ["q1"]
    body = captured["body"]
    assert body["model"] == "claude-opus-5-5"
    assert body["fallbacks"] == "default"
    assert body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert "thinking" not in body and "temperature" not in body
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "server-side-fallback-2026-07-01" in captured["headers"]["anthropic-beta"]
    assert brain.usage.input_tokens == 10 and brain.usage.output_tokens == 5

    reply["stop_reason"] = "refusal"
    with pytest.raises(ClaudeRefusal):
        brain.analyse_sample(video, "niche", [])


def test_database_url_gets_psycopg_driver():
    from app.config import Settings

    for raw in ("postgres://u:p@h:5432/db", "postgresql://u:p@h:5432/db"):
        assert Settings(database_url=raw).database_url == "postgresql+psycopg://u:p@h:5432/db"
    kept = "postgresql+psycopg://u:p@h/db"
    assert Settings(database_url=kept).database_url == kept


def test_adb_screenshot_falls_back_to_base64_through_shell():
    import base64

    png = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
    runner = Runner({
        "exec-out screencap": (0, b""),  # relay drops exec-out
        "screencap -p | base64": (0, base64.encodebytes(png)),
    })
    dev = AdbDeviceController("h:1", runner=runner)
    assert dev.screenshot() == png
    assert dev.screenshot() == png
    # The working method is remembered: exec-out is tried only once.
    assert sum("exec-out" in " ".join(c) for c in runner.calls) == 1


def test_adb_screenshot_failure_explains_why():
    runner = Runner({"screencap": (1, b"")})
    with pytest.raises(DeviceError) as exc:
        AdbDeviceController("h:1", runner=runner).screenshot()
    assert "exec-out: rc=1" in str(exc.value) and "shell base64: rc=1" in str(exc.value)


def test_adb_ui_dump_falls_back_to_shell_cat():
    xml = ('<?xml version="1.0"?><hierarchy><node text="Skip ad" resource-id="" class="b" package="p" '
           'content-desc="" clickable="true" bounds="[0,0][10,10]" /></hierarchy>')
    runner = Runner({"exec-out uiautomator": (0, b""), "shell cat /sdcard/research_ui.xml": (0, xml.encode())})
    els = AdbDeviceController("h:1", runner=runner).ui_elements()
    assert els[0].text == "Skip ad"


def test_missing_youtube_app_is_reported_clearly():
    runner = Runner({"monkey": (0, b"** No activities found to run, monkey aborted."),
                     "am start": (0, b"Error: Activity not started, unable to resolve Intent")})
    dev = AdbDeviceController("h:1", runner=runner)
    with pytest.raises(DeviceError, match="not installed on the phone"):
        dev.open_app("com.google.android.youtube")
    with pytest.raises(DeviceError, match="not installed on the phone"):
        dev.open_video("https://www.youtube.com/watch?v=abc")
