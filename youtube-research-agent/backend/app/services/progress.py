"""Live progress of a campaign's current run, for the dashboard's Agent card.

States: queued (button pressed, waiting for the worker) -> running (each
activity message updates the line) -> finished. Stored in Redis with an
expiry; best-effort, never fails a run or a request.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import redis

from app.config import get_settings

log = logging.getLogger(__name__)

ACTIVE_TTL_S = 3 * 60 * 60
FINISHED_TTL_S = 30 * 60


def _key(campaign_id: int) -> str:
    return f"research:progress:{campaign_id}"


def _redis() -> redis.Redis:
    return redis.Redis.from_url(get_settings().redis_url)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get(campaign_id: int) -> dict | None:
    try:
        raw = _redis().get(_key(campaign_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("progress read failed: %s", exc)
        return None
    return json.loads(raw) if raw else None


def set_state(campaign_id: int, state: str, message: str) -> None:
    try:
        current = get(campaign_id) or {}
        started = current.get("started_at") if state == "finished" or current.get("state") == state else None
        entry = {"state": state, "message": message[:300], "at": _now(), "started_at": started or _now()}
        ttl = FINISHED_TTL_S if state == "finished" else ACTIVE_TTL_S
        _redis().set(_key(campaign_id), json.dumps(entry), ex=ttl)
    except Exception as exc:  # noqa: BLE001
        log.warning("progress write failed: %s", exc)


def note(campaign_id: int, message: str) -> None:
    """Update the line of a queued or running run (no-op otherwise)."""
    current = get(campaign_id)
    if not current or current.get("state") not in ("queued", "running"):
        return
    set_state(campaign_id, "running", message)


def finish(campaign_id: int, message: str | None = None) -> None:
    current = get(campaign_id) or {}
    set_state(campaign_id, "finished", message or current.get("message") or "Run finished")
