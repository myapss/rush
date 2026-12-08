"""The latest phone screenshot, for the dashboard's "Phone screen" panel.

The worker publishes every screenshot the agent already takes (no extra
device calls) to Redis, downscaled, with a 15-minute expiry. The API serves
the latest one. Publishing never fails a run.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import redis

from app.config import get_settings
from app.services.device import to_jpeg

log = logging.getLogger(__name__)

IMAGE_KEY = "research:live-screen:jpeg"
META_KEY = "research:live-screen:meta"
TTL_S = 15 * 60


def _redis() -> redis.Redis:
    return redis.Redis.from_url(get_settings().redis_url)


def publish(png: bytes, transport: str | None = None) -> None:
    try:
        jpeg = to_jpeg(png, max_side=720, quality=70)
        meta = {"captured_at": datetime.now(timezone.utc).isoformat(), "transport": transport}
        r = _redis()
        pipe = r.pipeline()
        pipe.set(IMAGE_KEY, jpeg, ex=TTL_S)
        pipe.set(META_KEY, json.dumps(meta), ex=TTL_S)
        pipe.execute()
    except Exception as exc:  # noqa: BLE001 - the panel is best-effort
        log.warning("Could not publish the phone screen: %s", exc)


def latest_meta() -> dict | None:
    raw = _redis().get(META_KEY)
    return json.loads(raw) if raw else None


def latest_image() -> bytes | None:
    return _redis().get(IMAGE_KEY)


class PublishingDevice:
    """Wraps a device controller: every screenshot it takes is also published."""

    def __init__(self, inner) -> None:
        self._inner = inner

    def screenshot(self) -> bytes:
        png = self._inner.screenshot()
        active = getattr(self._inner, "active", self._inner)
        publish(png, "DeviceFarm HTTPS API" if type(active).__name__ == "DeviceFarmRestController" else "ADB")
        return png

    def __getattr__(self, name: str):
        return getattr(self._inner, name)
