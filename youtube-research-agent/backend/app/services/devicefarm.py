"""DeviceFarm.io phone power control: start a phone for a research run, read
its ADB address, and stop it afterwards so per-minute billing only covers the
run.

Only the documented REST routes the official DeviceFarm connector uses are
called (base ``https://devicefarm.io/api/v1``, ``Authorization: Bearer``):

    GET  /phones/{id}            status
    POST /phones/{id}/start      {"max_minutes": n}  (DeviceFarm stops it at the deadline)
    POST /phones/{id}/stop
    PUT  /phones/{id}/adb        {"enabled": true}
    GET  /phones/{id}/adb        {"host", "port", "password"}

Responses are wrapped as ``{"data": ..., "error": ...}``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import httpx

log = logging.getLogger(__name__)


class DeviceFarmError(Exception):
    def __init__(self, message: str, code: str | None = None, http_status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status


# Documented transient answers: retry after Retry-After (or a short pause).
RETRY_STATUSES = {429, 503}
MAX_RETRY_WAIT_S = 30.0


class DeviceFarmPhone:
    def __init__(
        self,
        api_key: str,
        phone_id: str,
        base_url: str = "https://devicefarm.io",
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not api_key or not phone_id:
            raise DeviceFarmError("DEVICEFARM_API_KEY and DEVICEFARM_PHONE_ID are required")
        self.phone_id = phone_id
        self._base = base_url.rstrip("/") + "/api/v1"
        self._key = api_key
        self._http = http or httpx.Client(timeout=70.0)
        self._sleep = sleep
        self._clock = clock

    # ------------------------------------------------------------------
    def _call(self, method: str, path: str, body: dict | None = None, attempts: int = 3) -> Any:
        for attempt in range(attempts):
            try:
                return self._call_once(method, path, body)
            except DeviceFarmError as exc:
                if exc.http_status not in RETRY_STATUSES or attempt == attempts - 1:
                    raise
                wait = getattr(exc, "retry_after", None) or 5.0
                self._sleep(min(float(wait), MAX_RETRY_WAIT_S))
        raise AssertionError("unreachable")

    def _call_once(self, method: str, path: str, body: dict | None) -> Any:
        try:
            resp = self._http.request(
                method,
                f"{self._base}/phones/{self.phone_id}{path}",
                json=body,
                headers={"Authorization": f"Bearer {self._key}", "Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise DeviceFarmError(f"DeviceFarm unreachable: {exc}") from exc
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        err = payload.get("error") if isinstance(payload, dict) else None
        if resp.status_code >= 400 or err:
            code = err.get("code") if isinstance(err, dict) else None
            detail = err.get("message") if isinstance(err, dict) else err
            error = DeviceFarmError(
                f"DeviceFarm {method} {path or '/'} failed ({resp.status_code}{', ' + code if code else ''}): "
                f"{detail or resp.text[:200]}",
                code=code, http_status=resp.status_code,
            )
            try:
                error.retry_after = float(resp.headers.get("retry-after", ""))
            except ValueError:
                error.retry_after = None
            raise error
        return payload.get("data", payload) if isinstance(payload, dict) else payload

    # ------------------------------------------------------------------
    def status(self) -> str:
        return str(self._call("GET", "")["status"])

    def start(self, max_minutes: int) -> str:
        return str(self._call("POST", "/start", {"max_minutes": int(max_minutes)}).get("status", ""))

    def stop(self) -> None:
        self._call("POST", "/stop")

    def wait_running(self, timeout_s: float = 240.0, poll_s: float = 6.0) -> None:
        deadline = self._clock() + timeout_s
        while True:
            state = self.status()
            if state == "running":
                return
            if state not in ("starting", "queued", "booting", "stopping"):
                raise DeviceFarmError(f"Phone is {state!r}, not starting")
            if self._clock() >= deadline:
                raise DeviceFarmError(f"Phone still {state!r} after {int(timeout_s)} s")
            self._sleep(poll_s)

    def enable_adb_address(self, timeout_s: float = 60.0, poll_s: float = 3.0) -> str:
        """Turn ADB on and return ``host:port`` (it can change on every boot)."""
        self._call("PUT", "/adb", {"enabled": True})
        deadline = self._clock() + timeout_s
        while True:
            try:
                info = self._call("GET", "/adb")
            except DeviceFarmError:
                info = {}
            host, port = (info or {}).get("host"), (info or {}).get("port")
            if host and port:
                return f"{host}:{port}"
            if self._clock() >= deadline:
                raise DeviceFarmError("ADB address not available after enabling ADB")
            self._sleep(poll_s)


class PhonePower:
    """Context manager around one research run.

    On enter: start the phone (unless it was already running), wait for it,
    enable ADB and return its address. On exit: stop the phone if this run
    started it. If anything fails on enter, the address is ``None`` and the
    run continues without the phone; ``error`` says why.
    """

    def __init__(self, phone: DeviceFarmPhone, max_minutes: int) -> None:
        self.phone = phone
        # DeviceFarm accepts 5..1440.
        self.max_minutes = max(5, min(1440, int(max_minutes)))
        self.started = False
        self.error: str | None = None

    def __enter__(self) -> str | None:
        try:
            if self.phone.status() != "running":
                # Marked before the call: a start that fails without a clear
                # answer (start_unconfirmed, a dropped connection) may still
                # boot the phone and bill it. A stop is safe on a stopped
                # phone, so exit always sends one after any start attempt.
                self.started = True
                log.info("DeviceFarm phone %s starting (max %s min)", self.phone.phone_id, self.max_minutes)
                self.phone.start(self.max_minutes)
            self.phone.wait_running()
            return self.phone.enable_adb_address()
        except DeviceFarmError as exc:
            self.error = str(exc)
            log.warning("DeviceFarm phone not available: %s", exc)
            return None

    def __exit__(self, *exc_info) -> None:
        if not self.started:
            return
        # stop_failed, phone_busy and upstream_busy leave the phone billing:
        # try a few times before relying on DeviceFarm's max_minutes deadline.
        for attempt in range(4):
            try:
                self.phone.stop()
                log.info("DeviceFarm phone %s stopped", self.phone.phone_id)
                return
            except DeviceFarmError as exc:
                log.warning("Stopping DeviceFarm phone failed (attempt %s): %s", attempt + 1, exc)
                if attempt < 3:
                    self.phone._sleep(10.0)
        log.error("Could not stop DeviceFarm phone %s; it stops itself within %s minutes",
                  self.phone.phone_id, self.max_minutes)
