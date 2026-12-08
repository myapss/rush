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
        with _phone_for_run(campaign_id) as run:
            return _agent_for(run).run_session(campaign_id, trigger)
    finally:
        try:
            lock.release()
        except redis.exceptions.LockError:
            pass


@celery_app.task(name="app.worker.analyse_sample", autoretry_for=(YouTubeError,), retry_backoff=30, max_retries=3)
def analyse_sample(sample_id: int) -> bool:
    with _phone_for_run(None) as run:
        return _agent_for(run).analyse_sample(sample_id)


class _NoPower:
    running = False

    def __enter__(self):
        return None

    def __exit__(self, *exc_info):
        return None


class _phone_for_run:
    """Starts the DeviceFarm phone for one run and stops it afterwards, when
    DEVICEFARM_API_KEY and DEVICEFARM_PHONE_ID are set. Otherwise a no-op and
    the fixed DEVICE_ADB_ADDRESS is used."""

    def __init__(self, campaign_id: int | None) -> None:
        self.campaign_id = campaign_id
        self.power = runtime.build_phone_power() or _NoPower()

    def __enter__(self) -> "_phone_for_run":
        self.address = self.power.__enter__()
        self.running = bool(getattr(self.power, "running", False))
        error = getattr(self.power, "error", None)
        if error:
            with session_scope() as db:
                activity.record(db, "device_power", f"Phone could not be started; continuing without it: {error}",
                                campaign_id=self.campaign_id, level="warning")
        elif getattr(self.power, "started", False):
            with session_scope() as db:
                activity.record(db, "device_power", "Phone started for this run (it is stopped when the run ends)",
                                campaign_id=self.campaign_id)
        return self

    def note_switch(self, reason: str) -> None:
        with session_scope() as db:
            activity.record(db, "device_transport",
                            f"ADB unavailable ({reason[:200]}); using DeviceFarm's HTTPS API for this run",
                            campaign_id=self.campaign_id, level="warning")

    def __exit__(self, *exc_info) -> None:
        self.power.__exit__(*exc_info)


def _agent_for(run: "_phone_for_run"):
    if runtime.devicefarm_enabled():
        if not run.running:
            return runtime.build_agent(static_device=False)  # no phone this run
        device = runtime.build_fallback_device(run.address, on_switch=run.note_switch)
        return runtime.build_agent(static_device=False, device=device)
    return runtime.build_agent()


@celery_app.task(name="app.worker.refresh_device_status")
def refresh_device_status() -> str:
    # Connect (adb connect is a no-op when already connected) so a phone that
    # was just switched on is picked up, and log the reason when it is not.
    if runtime.devicefarm_enabled():
        return _devicefarm_status()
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


def _devicefarm_status() -> str:
    """Report the phone's power state without starting or connecting to it:
    in DeviceFarm power mode the phone is normally off between runs."""
    power = runtime.build_phone_power()
    try:
        state = power.phone.status() if power else "unknown"
        error = None
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        state, error = "unknown", str(exc)
    with session_scope() as db:
        dev = db.query(DeviceConnection).order_by(DeviceConnection.id).first()
        if dev is None:
            return "no device row"
        dev.last_checked_at = utcnow()
        if error:
            dev.status = DeviceStatus.ERROR
            dev.last_error = f"DeviceFarm API: {error}"
        elif state == "running" and _redis().get(DEVICE_LOCK) is not None:
            dev.status = DeviceStatus.CONNECTED
            dev.last_seen_at = utcnow()
            dev.last_error = "In use by a research run"
        else:
            dev.status = DeviceStatus.DISCONNECTED
            dev.last_error = (f"DeviceFarm phone is {state}. It is started automatically for each research run "
                              "and stopped afterwards.")
        return f"devicefarm: {state}"
