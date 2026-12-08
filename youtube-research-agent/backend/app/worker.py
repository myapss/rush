"""Celery app: background research sessions and the scheduler tick (Celery beat)."""

from __future__ import annotations

import logging

import redis
from celery import Celery

from app import runtime
from app.agent import activity
from app.agent.scheduler import campaigns_due
from app.config import get_settings
from app.db import session_scope
from app.models import DeviceConnection, DeviceStatus, utcnow
from app.services.device import DeviceError
from app.services.youtube import YouTubeError

log = logging.getLogger(__name__)
settings = get_settings()

celery_app = Celery("research", broker=settings.redis_url, backend=settings.redis_url)
celery_app.conf.update(
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_track_started=True,
    timezone="UTC",
    beat_schedule={
        "scheduler-tick": {"task": "app.worker.scheduler_tick", "schedule": float(settings.scheduler_tick_seconds)},
        "device-health": {"task": "app.worker.refresh_device_status", "schedule": 300.0},
    },
)

DEVICE_LOCK = "research:device-lock"
LOCK_TIMEOUT = settings.session_stale_after_minutes * 60


def _redis() -> redis.Redis:
    return redis.Redis.from_url(settings.redis_url)


@celery_app.task(name="app.worker.scheduler_tick")
def scheduler_tick() -> list[int]:
    with session_scope() as db:
        due = campaigns_due(db, utcnow())
    if due:
        run_research_session.delay(due[0], "schedule")
    return due[:1]


@celery_app.task(
    name="app.worker.run_research_session",
    bind=True,
    autoretry_for=(ConnectionError, redis.ConnectionError),
    retry_backoff=30,
    max_retries=5,
)
def run_research_session(self, campaign_id: int, trigger: str = "schedule") -> int | None:
    # One session at a time: there is exactly one research phone.
    lock = _redis().lock(DEVICE_LOCK, timeout=LOCK_TIMEOUT, blocking=False)
    if not lock.acquire():
        log.info("Device busy; skipping session for campaign %s", campaign_id)
        return None
    try:
        return runtime.build_agent().run_session(campaign_id, trigger)
    finally:
        try:
            lock.release()
        except redis.exceptions.LockError:
            pass


@celery_app.task(name="app.worker.analyse_sample", autoretry_for=(YouTubeError,), retry_backoff=30, max_retries=3)
def analyse_sample(sample_id: int) -> bool:
    return runtime.build_agent().analyse_sample(sample_id)


@celery_app.task(name="app.worker.refresh_device_status")
def refresh_device_status() -> str:
    # Connect (adb connect is a no-op when already connected) so a phone that
    # was just switched on is picked up, and log the reason when it is not.
    status = check_device(connect=True)
    with session_scope() as db:
        dev = db.query(DeviceConnection).order_by(DeviceConnection.id).first()
        detail = dev.last_error if dev else None
    return f"{status}: {detail}" if detail else status


def check_device(connect: bool = False) -> str:
    device = runtime.build_device()
    with session_scope() as db:
        dev = db.query(DeviceConnection).order_by(DeviceConnection.id).first()
        if dev is None:
            return "no device row"
        dev.last_checked_at = utcnow()
        if device is None:
            dev.status = DeviceStatus.NOT_CONFIGURED
            dev.last_error = "DEVICE_ADB_ADDRESS is not set"
            return dev.status.value
        # Avoid touching the device while a session is using it.
        if _redis().get(DEVICE_LOCK) is not None and not connect:
            return dev.status.value
        try:
            info = device.connect() if connect else device.status()
        except DeviceError as exc:
            dev.status = DeviceStatus.DISCONNECTED
            dev.last_error = str(exc)
            activity.record(db, "device_check", f"Device unavailable: {exc}", level="warning")
            return dev.status.value
        if info.connected:
            dev.status = DeviceStatus.CONNECTED
            dev.last_seen_at = utcnow()
            dev.model = info.model or dev.model
            dev.android_version = info.android_version or dev.android_version
            dev.last_error = info.detail
        else:
            dev.status = DeviceStatus.DISCONNECTED
            dev.last_error = info.detail
        return dev.status.value
