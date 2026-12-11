"""DeviceFarm.io phone power control: start a phone for a research run, read
its ADB address, and stop it afterwards so per-minute billing only covers the
run.

Only the documented REST routes the official DeviceFarm connector uses are
called (base ``https://devicefarm.io/api/v1``, ``Authorization: Bearer``):

    GET  /phones                 list the account's phones
    GET  /phones/{id}            status
    POST /phones/{id}/start      {"max_minutes": n}  (DeviceFarm stops it at the deadline)
    POST /phones/{id}/stop
    POST /phones/{id}/apps       {"app_id": ...}  install an app from the account's catalog
    PUT  /phones/{id}/adb        {"enabled": true}
    GET  /phones/{id}/adb        {"host", "port", "password"}

Responses are wrapped as ``{"data": ..., "error": ...}``.
"""

from __future__ import annotations

import logging
import shlex
import time
from collections.abc import Callable
from typing import Any

import httpx

from app.services.device import DeviceError, DeviceInfo, DeviceUnavailable, GuardedController
from app.services.ui import EngagementGuard, UiElement, parse_ui_dump

log = logging.getLogger(__name__)


class DeviceFarmError(Exception):
    def __init__(self, message: str, code: str | None = None, http_status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status


# Documented transient answers: retry after Retry-After (or a short pause).
RETRY_STATUSES = {429, 503}
MAX_RETRY_WAIT_S = 30.0


PHONE_FIELDS = ("id", "name", "brand", "model", "android", "status")


def list_phones(api_key: str, base_url: str = "https://devicefarm.io", http: httpx.Client | None = None) -> list[dict]:
    """The account's phones, with only the fields the dashboard shows
    (never ADB passwords or other connection details)."""
    if not api_key:
        raise DeviceFarmError("DEVICEFARM_API_KEY is not set")
    client = http or httpx.Client(timeout=30.0)
    try:
        resp = client.get(base_url.rstrip("/") + "/api/v1/phones",
                          headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise DeviceFarmError(f"DeviceFarm unreachable: {exc}") from exc
    try:
        payload = resp.json()
    except ValueError:
        payload = {}
    if resp.status_code >= 400 or (isinstance(payload, dict) and payload.get("error")):
        raise DeviceFarmError(f"DeviceFarm GET /phones failed ({resp.status_code})", http_status=resp.status_code)
    data = payload.get("data", payload) if isinstance(payload, dict) else payload
    if isinstance(data, dict):
        data = data.get("phones") or data.get("items") or []
    phones = [{k: p.get(k) for k in PHONE_FIELDS} for p in data or [] if isinstance(p, dict) and p.get("id")]
    phones.sort(key=lambda p: (str(p.get("name") or ""), str(p["id"])))
    return phones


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

    def install_app(self, app_id: str) -> None:
        """Install an app from the account's DeviceFarm app catalog (phone must be running)."""
        self._call("POST", "/apps", {"app_id": app_id})

    def stop(self) -> None:
        self._call("POST", "/stop")

    def wait_stopped(self, timeout_s: float = 120.0, poll_s: float = 5.0) -> None:
        deadline = self._clock() + timeout_s
        while True:
            state = self.status()
            if state == "stopped":
                return
            if self._clock() >= deadline:
                raise DeviceFarmError(f"Phone still {state!r} {int(timeout_s)} s after stopping it")
            self._sleep(poll_s)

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

    def __init__(self, phone: DeviceFarmPhone, max_minutes: int, use_adb: bool = True) -> None:
        self.phone = phone
        self.use_adb = use_adb
        # DeviceFarm accepts 5..1440.
        self.max_minutes = max(5, min(1440, int(max_minutes)))
        self.started = False
        self.restarted = False
        self.running = False
        self.error: str | None = None
        self.adb_error: str | None = None

    def __enter__(self) -> str | None:
        """Returns the ADB address, or None. `running` says whether the phone
        is up (then the HTTPS API can drive it even without ADB)."""
        try:
            state = self.phone.status()
            # Marked before any call: a start that fails without a clear
            # answer (start_unconfirmed, a dropped connection) may still boot
            # the phone and bill it. A stop is safe on a stopped phone, so
            # exit always sends one after any start attempt.
            self.started = True
            if state != "stopped":
                # Already on (left on, or opened by hand): its screen may be
                # anywhere (e.g. the notification shade pulled down). Restart
                # it so the run starts from a clean phone.
                log.info("DeviceFarm phone %s is %s; restarting it for a clean start", self.phone.phone_id, state)
                self.restarted = True
                self.phone.stop()
                self.phone.wait_stopped()
            log.info("DeviceFarm phone %s starting (max %s min)", self.phone.phone_id, self.max_minutes)
            self.phone.start(self.max_minutes)
            self.phone.wait_running()
        except DeviceFarmError as exc:
            self.error = str(exc)
            log.warning("DeviceFarm phone not available: %s", exc)
            return None
        self.running = True
        if not self.use_adb:
            return None  # driven over HTTPS; leave the ADB port closed
        try:
            return self.phone.enable_adb_address()
        except DeviceFarmError as exc:
            self.adb_error = str(exc)
            log.warning("ADB not available on the DeviceFarm phone: %s", exc)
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


# ----------------------------------------------------------------------
# HTTPS fallback transport
# ----------------------------------------------------------------------
class DeviceFarmRestController(GuardedController):
    """Drives the phone through DeviceFarm's HTTPS API instead of ADB:
    `POST /shell` for commands, `POST /screenshot` for frames and
    `POST /ui-dump?format=xml` for the screen layout. Slower than ADB (seconds
    per call, a per-minute operations budget), so it is the fallback when ADB
    cannot connect. The research actions and their guardrails are the same
    `GuardedController` code ADB uses; there is no free-form command method.
    """

    def __init__(
        self,
        phone: DeviceFarmPhone,
        youtube_package: str = "com.google.android.youtube",
        allowed_packages: tuple[str, ...] = ("com.google.android.youtube",),
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.phone = phone
        self.youtube_package = youtube_package
        self.allowed_packages = set(allowed_packages) | ({youtube_package} if youtube_package else set())
        self.guard = EngagementGuard()
        self._sleep = sleep
        self._clock = clock
        self._last_tap: float | None = None

    def _api(self, method: str, path: str, body: dict | None = None) -> Any:
        try:
            return self.phone._call(method, path, body)
        except DeviceFarmError as exc:
            if exc.code == "phone_not_running":
                raise DeviceUnavailable(str(exc)) from exc
            raise DeviceError(str(exc)) from exc

    def _shell(self, *args: str) -> str:
        data = self._api("POST", "/shell", {"cmd": shlex.join(args)}) or {}
        out = str(data.get("output") or "").strip()
        if data.get("ok") is False:
            raise DeviceError(f"shell {' '.join(args[:3])} failed: {out[:300]}")
        return out

    def screenshot(self) -> bytes:
        data = self._api("POST", "/screenshot", {"keep_on_device": False}) or {}
        url = data.get("url")
        if not url or not str(url).startswith("https://devicefarm.io/"):
            raise DeviceError("DeviceFarm screenshot returned no link")
        try:
            resp = self.phone._http.get(url)
        except httpx.HTTPError as exc:
            raise DeviceError(f"Could not download the screenshot: {exc}") from exc
        if resp.status_code != 200 or not resp.content.startswith(b"\x89PNG"):
            raise DeviceError(f"Screenshot download failed ({resp.status_code})")
        return resp.content

    def _read_ui(self) -> list[UiElement]:
        data = self._api("POST", "/ui-dump?format=xml")
        xml = data if isinstance(data, str) else (data or {}).get("xml") if isinstance(data, dict) else None
        if xml:
            return parse_ui_dump(xml)
        elements = (data or {}).get("elements") if isinstance(data, dict) else None
        if not elements:
            raise DeviceError("DeviceFarm ui-dump returned no layout")
        # The element list has no focus flag, so typing (which needs a
        # focused search box) is refused on it: the guard fails closed.
        return [
            UiElement(
                text=e.get("text") or "", desc=e.get("desc") or "", resource_id=e.get("resource_id") or "",
                class_name=e.get("class") or "", package=e.get("package") or "",
                clickable=bool(e.get("clickable")), bounds=tuple(e.get("bounds") or (0, 0, 0, 0)),
            )
            for e in elements
        ]

    # -- connection ------------------------------------------------------
    def status(self) -> DeviceInfo:
        try:
            data = self.phone._call("GET", "")
        except DeviceFarmError as exc:
            return DeviceInfo(connected=False, serial=self.phone.phone_id, detail=str(exc))
        running = data.get("status") == "running"
        return DeviceInfo(
            connected=running,
            serial=self.phone.phone_id,
            model=" ".join(x for x in (data.get("brand"), data.get("model")) if x) or None,
            android_version=str(data.get("android") or "").replace("Android ", "") or None,
            detail="via DeviceFarm HTTPS API" if running else f"phone is {data.get('status')}",
        )

    def connect(self) -> DeviceInfo:
        return self.status()

    def ensure_connected(self) -> DeviceInfo:
        info = self.status()
        if not info.connected:
            raise DeviceUnavailable(info.detail or "phone not running")
        return info


class FallbackDeviceController:
    """ADB first; if ADB cannot connect, the rest of the run uses DeviceFarm's
    HTTPS API. The switch happens once, at connection time, so a run never
    mixes transports mid-gesture."""

    def __init__(self, primary, fallback, on_switch: Callable[[str], None] | None = None) -> None:
        self.primary = primary
        self.fallback = fallback
        self.active = primary if primary is not None else fallback
        self.on_switch = on_switch
        self.switched_reason: str | None = None if primary is not None else "no ADB address"
        self._https_shots = False

    def _switch(self, reason: str) -> None:
        self.active = self.fallback
        self.switched_reason = reason
        log.warning("ADB unavailable (%s); using DeviceFarm HTTPS API", reason)
        if self.on_switch:
            self.on_switch(reason)

    def ensure_connected(self) -> DeviceInfo:
        if self.active is self.primary:
            try:
                return self.primary.ensure_connected()
            except DeviceError as exc:
                self._switch(str(exc))
        return self.active.ensure_connected()

    def connect(self) -> DeviceInfo:
        return self.ensure_connected()

    def status(self) -> DeviceInfo:
        return self.active.status()

    def screenshot(self) -> bytes:
        """ADB screenshot; if ADB cannot capture (but is otherwise working),
        DeviceFarm's HTTPS screenshot instead, for the rest of the run."""
        if self.active is self.primary and not self._https_shots:
            try:
                return self.primary.screenshot()
            except DeviceError as exc:
                self._https_shots = True
                log.warning("ADB screenshot failed (%s); using DeviceFarm HTTPS screenshots", exc)
                if self.on_switch:
                    self.on_switch(f"screenshots only: {exc}")
        return self.fallback.screenshot()

    def __getattr__(self, name: str):
        # open_app, open_video, screenshot, ui_elements, tap, swipe,
        # press_back, type_search, stop_playback
        return getattr(self.active, name)


class LazyPhoneDevice:
    """Starts the DeviceFarm phone only when the run first needs it (a
    status check before searching in the app or watching), then behaves as
    the ADB-first `FallbackDeviceController`. `close()` stops the phone if it
    was started. A run that never touches the phone costs no phone minutes."""

    def __init__(
        self,
        power: PhonePower,
        build: Callable[[str | None], Any],
        on_event: Callable[[str, str, str], None] | None = None,
        install: tuple[str, str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        # install: (package, DeviceFarm catalog app id) to install on a phone
        # that lacks it, e.g. a newly added phone without YouTube.
        self._install = install
        self._sleep = sleep
        self._power = power
        self._build = build
        self._on_event = on_event or (lambda event, message, level: None)
        self._device: Any = None
        self._failed: str | None = None
        self._entered = False

    def _ensure(self):
        if self._device is not None:
            return self._device
        if self._failed is not None:
            raise DeviceUnavailable(self._failed)
        self._entered = True
        self._on_event("device_power", "Starting the phone for this run", "info")
        address = self._power.__enter__()
        if not self._power.running:
            self._failed = f"Phone could not be started: {self._power.error}"
            self._on_event("device_power", f"{self._failed}; continuing without it", "warning")
            raise DeviceUnavailable(self._failed)
        device = self._build(address)
        self._on_event("device_power", ("Phone was already on: restarted it for a clean start"
                                         if getattr(self._power, "restarted", False) else "Phone started")
                       + " (it is stopped when the run ends)", "info")
        if self._install:
            self._install_if_missing(device, *self._install)
        self._device = device
        return self._device

    def _install_if_missing(self, device, package: str, app_id: str, timeout_s: float = 300.0) -> None:
        try:
            if device.has_package(package):
                return
            self._on_event("device_app", f"{package} is not on this phone; installing it from DeviceFarm", "info")
            self._power.phone.install_app(app_id)
            waited = 0.0
            while waited < timeout_s:
                self._sleep(10.0)
                waited += 10.0
                if device.has_package(package):
                    self._on_event("device_app", f"{package} installed", "info")
                    return
            self._on_event("device_app", f"{package} did not finish installing within {int(timeout_s)} s",
                           "warning")
        except Exception as exc:  # noqa: BLE001 - the run reports a missing app clearly later
            self._on_event("device_app", f"Could not install {package}: {exc}", "warning")

    @property
    def started(self) -> bool:
        return self._device is not None

    def status(self) -> DeviceInfo:
        try:
            return self._ensure().status()
        except DeviceUnavailable as exc:
            return DeviceInfo(connected=False, serial=self._power.phone.phone_id, detail=str(exc))

    def connect(self) -> DeviceInfo:
        return self._ensure().ensure_connected()

    def ensure_connected(self) -> DeviceInfo:
        return self._ensure().ensure_connected()

    def close(self) -> None:
        if self._entered:
            self._power.__exit__(None, None, None)

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._ensure(), name)
