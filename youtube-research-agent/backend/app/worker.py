"""Celery app: background research sessions and the scheduler tick (Celery beat)."""

from __future__ import annotations

import logging

import redis
from celery import Celery
from celery.signals import worker_ready

from app import runtime
from app.agent import activity
from app.agent.scheduler import campaigns_due
from app.config import get_settings
from app.db import session_scope
from sqlalchemy import select
from app.models import AgentSettings, DeviceConnection, DeviceStatus, ResearchSession, SampleVideo, SessionStatus, utcnow
from app.services.device import DeviceError
from app.services import phones, progress
from app.services.devicefarm import LazyPhoneDevice
from app.services.youtube import YouTubeError

log = logging.getLogger(__name__)
settings = get_settings()

celery_app = Celery("research", broker=settings.redis_url, backend=settings.redis_url)
celery_app.conf.update(
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    # Redis hands an unacknowledged task out again after this long. Runs can
    # last up to the stale timeout, so wait longer than that (default 1 h
    # re-queued every run over an hour).
    broker_transport_options={"visibility_timeout": settings.session_stale_after_minutes * 60 + 3600},
    # One process per parallel run (each run holds its own phone).
    worker_concurrency=max(1, min(20, settings.max_parallel_runs)),
    task_track_started=True,
    timezone="UTC",
    beat_schedule={
        # A tick that waited behind a long run is stale: drop it instead of
        # letting a backlog of ticks queue a burst of runs afterwards.
        "scheduler-tick": {"task": "app.worker.scheduler_tick", "schedule": float(settings.scheduler_tick_seconds),
                           "options": {"expires": float(settings.scheduler_tick_seconds)}},
        "device-health": {"task": "app.worker.refresh_device_status", "schedule": 300.0},
    },
)

LOCK_TIMEOUT = settings.session_stale_after_minutes * 60


def _redis() -> redis.Redis:
    return redis.Redis.from_url(settings.redis_url)


@worker_ready.connect
def _recover_after_restart(**_kwargs) -> None:
    """This is the only worker, so when it starts no run can be in progress:
    a run that a restart or redeploy cut off would otherwise keep its phone
    lock (new runs skipped), stay 'running' until the stale timeout, and
    leave its phone on."""
    try:
        recover_interrupted_runs()
    except Exception:  # noqa: BLE001 - never stop the worker from starting
        log.exception("Recovery after restart failed")


def recover_interrupted_runs() -> int:
    r = _redis()
    held = phones.busy_phone_ids(r)
    for key in list(r.scan_iter(phones.PHONE_LOCK_PREFIX + "*")) + [phones.CLAIM_MUTEX]:
        r.delete(key)
    for key in r.scan_iter("research:queued:*"):
        r.delete(key)
    now = utcnow()
    with session_scope() as db:
        cut_off = db.scalars(select(ResearchSession).where(ResearchSession.status == SessionStatus.RUNNING)).all()
        for s in cut_off:
            s.status = SessionStatus.ABORTED
            s.finished_at = now
            s.error = "The worker restarted during this run; marked aborted"
            activity.record(db, "session_aborted", s.error, campaign_id=s.campaign_id, session_id=s.id, level="warning")
            progress.finish(s.campaign_id, "Run interrupted: the worker restarted")
    # Stop the phones the cut-off runs were using (never a phone nobody here locked).
    for phone_id in held - {phones.FIXED_PHONE}:
        power = runtime.build_phone_power(phone_id)
        if power is None:
            break
        try:
            if power.phone.status() not in ("stopped",):
                power.phone.stop()
                log.info("Stopped DeviceFarm phone %s left on by an interrupted run", phone_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not check/stop phone %s after restart: %s", phone_id, exc)
    return len(cut_off)


QUEUED_KEY = "research:queued:{}"


@celery_app.task(name="app.worker.scheduler_tick")
def scheduler_tick() -> list[int]:
    _ensure_phone_list()
    with session_scope() as db:
        due = campaigns_due(db, utcnow(), max_parallel=settings.max_parallel_runs)
    if not due:
        return []
    r = _redis()
    # Free slots: parallel limit minus runs holding a phone and runs queued but not started.
    free = (max(1, settings.max_parallel_runs) - len(phones.busy_phone_ids(r))
            - sum(1 for _ in r.scan_iter("research:queued:*")))
    started = []
    for cid in due:
        if len(started) >= free:
            break
        # At most one queued scheduled run per campaign.
        if r.set(QUEUED_KEY.format(cid), "1", nx=True, ex=LOCK_TIMEOUT):
            run_research_session.delay(cid, "schedule")
            started.append(cid)
    return started


def _ensure_phone_list() -> None:
    """Keep the dashboard's phone list filled (the API may not hold the
    DeviceFarm key): fetch it whenever it is missing."""
    if not runtime.devicefarm_enabled():
        return
    try:
        r = _redis()
        if not r.exists(phones.CACHE_KEY):
            phones.known_phones(r, runtime.list_phones)
    except Exception as exc:  # noqa: BLE001 - never block scheduling
        log.warning("Could not refresh the phone list: %s", exc)


def _still_due(campaign_id: int) -> bool:
    with session_scope() as db:
        return campaign_id in campaigns_due(db, utcnow(), max_parallel=settings.max_parallel_runs)


@celery_app.task(
    name="app.worker.run_research_session",
    bind=True,
    autoretry_for=(ConnectionError, redis.ConnectionError),
    retry_backoff=30,
    max_retries=5,
)
def run_research_session(self, campaign_id: int, trigger: str = "schedule") -> int | None:
    if _is_redelivery(self):
        # A run cut off by a worker restart comes back from the queue (acks_late).
        # It was already marked aborted on start-up; replaying an old click or
        # schedule tick would surprise the user and spend phone minutes.
        log.info("Not replaying run for campaign %s after a worker restart", campaign_id)
        return None
    if trigger == "schedule":
        _redis().delete(QUEUED_KEY.format(campaign_id))
        if not _still_due(campaign_id):
            log.info("Scheduled run for campaign %s is no longer due; not starting it", campaign_id)
            return None
    claim, why = _claim(_wanted_phone(campaign_id=campaign_id))
    if claim is None:
        log.info("No phone for campaign %s: %s", campaign_id, why)
        progress.finish(campaign_id, f"Skipped: {why}")
        return None
    progress.set_state(campaign_id, "running", f"Run started on {claim.name}" if claim.phone_id else "Run started")
    try:
        with _phone_for_run(campaign_id, claim.phone_id) as run:
            return _agent_for(run).run_session(campaign_id, trigger)
    except Exception as exc:
        progress.finish(campaign_id, f"Run failed: {exc}")
        raise
    finally:
        progress.finish(campaign_id)
        claim.release()


def _wanted_phone(campaign_id: int | None = None, sample_id: int | None = None) -> str | None:
    """The campaign's chosen phone, or None for any free phone."""
    with session_scope() as db:
        if sample_id is not None:
            sample = db.get(SampleVideo, sample_id)
            campaign_id = sample.campaign_id if sample else None
        if campaign_id is None:
            return None
        s = db.scalars(select(AgentSettings).where(AgentSettings.campaign_id == campaign_id)).first()
        return s.phone_id if s else None


def _claim(wanted: str | None) -> tuple[phones.Claim | None, str]:
    df = runtime.devicefarm_enabled()
    return phones.claim_phone(
        _redis(),
        wanted=wanted if df else None,
        default_id=settings.devicefarm_phone_id if df else None,
        fetch=runtime.list_phones,
        max_parallel=settings.max_parallel_runs,
        timeout_s=LOCK_TIMEOUT,
    )


def _is_redelivery(task) -> bool:
    info = getattr(task.request, "delivery_info", None) or {}
    return bool(info.get("redelivered"))


@celery_app.task(name="app.worker.analyse_sample", bind=True, autoretry_for=(YouTubeError,), retry_backoff=30,
                 max_retries=3)
def analyse_sample(self, sample_id: int) -> bool:
    claim, why = _claim(_wanted_phone(sample_id=sample_id))
    if claim is None:
        # Wait for the phone (up to about an hour) rather than analyse blind.
        log.info("Sample %s waiting for a phone: %s", sample_id, why)
        raise self.retry(countdown=120, max_retries=30)
    try:
        with _phone_for_run(None, claim.phone_id) as run:
            return _agent_for(run).analyse_sample(sample_id)
    finally:
        claim.release()


class _phone_for_run:
    """In DeviceFarm power mode, gives the run a phone that starts only on
    first use (LazyPhoneDevice) and is stopped when the run ends. Otherwise a
    no-op, and the fixed DEVICE_ADB_ADDRESS is used."""

    def __init__(self, campaign_id: int | None, phone_id: str | None = None) -> None:
        self.campaign_id = campaign_id
        self.phone_id = phone_id
        self.device = None

    def __enter__(self) -> "_phone_for_run":
        power = runtime.build_phone_power(self.phone_id)
        if power is not None:
            self.device = LazyPhoneDevice(
                power,
                lambda address: runtime.build_fallback_device(address, on_switch=self.note_switch,
                                                              phone_id=self.phone_id),
                on_event=self.note,
                install=((settings.device_youtube_package, settings.devicefarm_youtube_app_id)
                         if settings.devicefarm_youtube_app_id else None),
            )
        return self

    def note(self, event: str, message: str, level: str = "info") -> None:
        with session_scope() as db:
            activity.record(db, event, message, campaign_id=self.campaign_id, level=level)

    def note_switch(self, reason: str) -> None:
        self.note("device_transport", f"ADB unavailable ({reason[:200]}); using DeviceFarm's HTTPS API",
                  "warning")

    def __exit__(self, *exc_info) -> None:
        if self.device is not None:
            self.device.close()


def _agent_for(run: _phone_for_run):
    if runtime.devicefarm_enabled():
        return runtime.build_agent(static_device=False, device=run.device)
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
        if phones.busy_phone_ids(_redis()) and not connect:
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
    phones.known_phones(_redis(), runtime.list_phones)  # keep the dashboard's phone list fresh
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
        elif state == "running" and settings.devicefarm_phone_id in phones.busy_phone_ids(_redis()):
            dev.status = DeviceStatus.CONNECTED
            dev.last_seen_at = utcnow()
            dev.last_error = "In use by a research run"
        else:
            dev.status = DeviceStatus.DISCONNECTED
            dev.last_error = (f"DeviceFarm phone is {state}. It is started automatically for each research run "
                              "and stopped afterwards.")
        return f"devicefarm: {state}"
