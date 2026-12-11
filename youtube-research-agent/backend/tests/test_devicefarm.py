"""DeviceFarm phone power: start for a run, read ADB, always stop."""

import json

import httpx
import pytest

from app.services.devicefarm import DeviceFarmError, DeviceFarmPhone, PhonePower

PID = "phone-1"


class FakeFarm:
    def __init__(self, status="stopped", boots=2, adb_ready_after=1, fail_start=False,
                 start_answer=None, stop_failures=0, busy_first=0):
        self.status = status
        self.boots = boots
        self.adb_ready_after = adb_ready_after
        self.fail_start = fail_start
        self.adb = False
        self.calls: list[tuple[str, str, dict | None]] = []
        self.start_answer = start_answer
        self.stop_failures = stop_failures
        self.busy_first = busy_first

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer k"
        path = request.url.path.removeprefix(f"/api/v1/phones/{PID}")
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body))
        if self.busy_first > 0:
            self.busy_first -= 1
            return httpx.Response(429, headers={"Retry-After": "2"},
                                  json={"data": None, "error": {"code": "rate_limited", "message": "slow down"}})
        if (request.method, path) == ("GET", ""):
            if self.status == "starting":
                self.boots -= 1
                if self.boots <= 0:
                    self.status = "running"
            return httpx.Response(200, json={"data": {"id": PID, "status": self.status}, "error": None})
        if (request.method, path) == ("POST", "/start"):
            if self.fail_start:
                return httpx.Response(402, json={"data": None, "error": {"message": "no runtime minutes left"}})
            self.status = "starting"
            if self.start_answer == "unconfirmed":
                return httpx.Response(504, json={"data": None, "error": {"code": "start_unconfirmed", "message": "no answer"}})
            return httpx.Response(202, json={"data": {"id": PID, "status": "starting"}, "error": None})
        if (request.method, path) == ("POST", "/stop"):
            if self.stop_failures > 0:
                self.stop_failures -= 1
                return httpx.Response(502, json={"data": None, "error": {"code": "stop_failed", "message": "still billing"}})
            self.status = "stopped"
            return httpx.Response(200, json={"data": {"id": PID, "status": "stopped"}, "error": None})
        if (request.method, path) == ("PUT", "/adb"):
            self.adb = body["enabled"]
            return httpx.Response(200, json={"data": {"adb": self.adb}, "error": None})
        if (request.method, path) == ("GET", "/adb"):
            self.adb_ready_after -= 1
            if self.adb_ready_after > 0:
                return httpx.Response(200, json={"data": {"host": None, "port": None}, "error": None})
            return httpx.Response(200, json={"data": {"host": "1.2.3.4", "port": "27064", "password": "x"}, "error": None})
        return httpx.Response(404, json={"data": None, "error": "not found"})


def phone(farm: FakeFarm) -> DeviceFarmPhone:
    t = [0.0]

    def sleep(s):
        t[0] += s

    return DeviceFarmPhone("k", PID, http=httpx.Client(transport=httpx.MockTransport(farm.handler)),
                           sleep=sleep, clock=lambda: t[0])


def test_run_starts_phone_reads_adb_and_stops_it():
    farm = FakeFarm(adb_ready_after=2)
    with PhonePower(phone(farm), max_minutes=25) as address:
        assert address == "1.2.3.4:27064"
        assert farm.status == "running" and farm.adb is True
    assert farm.status == "stopped"
    assert ("POST", "/start", {"max_minutes": 25}) in farm.calls
    assert farm.calls[-1][:2] == ("POST", "/stop")


def test_phone_is_stopped_even_when_the_run_fails():
    farm = FakeFarm()
    with pytest.raises(RuntimeError):
        with PhonePower(phone(farm), max_minutes=10):
            raise RuntimeError("agent crashed")
    assert farm.status == "stopped"


def test_phone_already_running_is_restarted_then_stopped():
    farm = FakeFarm(status="running")
    power = PhonePower(phone(farm), max_minutes=10)
    with power as address:
        assert address == "1.2.3.4:27064" and power.restarted
        paths = [c[1] for c in farm.calls]
        assert paths.index("/stop") < paths.index("/start")  # stopped first, then a fresh start
    assert farm.status == "stopped"


def test_start_failure_continues_without_phone():
    farm = FakeFarm(fail_start=True)
    power = PhonePower(phone(farm), max_minutes=10)
    with power as address:
        assert address is None
    assert "no runtime minutes left" in (power.error or "")
    # A stop is always sent after a start attempt (safe on a stopped phone).
    assert farm.calls[-1][:2] == ("POST", "/stop")


def test_boot_timeout_is_an_error_and_phone_is_stopped():
    farm = FakeFarm(boots=10_000)
    power = PhonePower(phone(farm), max_minutes=10)
    with power as address:
        assert address is None
    assert "still 'starting'" in (power.error or "")
    assert farm.status == "stopped"


def test_requires_key_and_phone():
    with pytest.raises(DeviceFarmError):
        DeviceFarmPhone("", PID)


def test_max_minutes_is_kept_within_devicefarm_limits():
    assert PhonePower(phone(FakeFarm()), max_minutes=1).max_minutes == 5
    assert PhonePower(phone(FakeFarm()), max_minutes=5000).max_minutes == 1440


def test_unconfirmed_start_is_still_stopped():
    farm = FakeFarm(start_answer="unconfirmed")
    power = PhonePower(phone(farm), max_minutes=10)
    with power as address:
        assert address is None
    assert "start_unconfirmed" in (power.error or "")
    assert farm.status == "stopped"


def test_failed_stop_is_retried():
    farm = FakeFarm(stop_failures=2)
    with PhonePower(phone(farm), max_minutes=10):
        pass
    assert farm.status == "stopped"
    assert sum(1 for c in farm.calls if c[1] == "/stop") == 3


def test_rate_limit_is_waited_out():
    farm = FakeFarm(status="running", busy_first=2)
    with PhonePower(phone(farm), max_minutes=10) as address:
        assert address == "1.2.3.4:27064"


def test_lazy_phone_is_not_started_when_unused():
    from app.services.devicefarm import LazyPhoneDevice

    farm = FakeFarm()
    lazy = LazyPhoneDevice(PhonePower(phone(farm), 10), build=lambda addr: None)
    lazy.close()
    assert farm.calls == []


def test_lazy_phone_starts_on_first_use_and_stops_on_close():
    from app.services.device import DeviceInfo
    from app.services.devicefarm import LazyPhoneDevice

    class Dev:
        def __init__(self, addr):
            self.addr = addr

        def status(self):
            return DeviceInfo(connected=True, serial=self.addr)

        def screenshot(self):
            return b"png"

    farm = FakeFarm()
    events = []
    lazy = LazyPhoneDevice(PhonePower(phone(farm), 10), build=Dev, on_event=lambda *a: events.append(a[1]))
    assert lazy.status().serial == "1.2.3.4:27064"
    assert lazy.screenshot() == b"png"
    assert sum(1 for c in farm.calls if c[1] == "/start") == 1
    lazy.close()
    assert farm.status == "stopped"
    assert events[0].startswith("Starting the phone") and events[1].startswith("Phone started")


def test_lazy_phone_that_cannot_start_reports_and_is_not_retried():
    from app.services.devicefarm import LazyPhoneDevice

    farm = FakeFarm(fail_start=True)
    lazy = LazyPhoneDevice(PhonePower(phone(farm), 10), build=lambda addr: None)
    assert lazy.status().connected is False
    assert lazy.status().connected is False
    assert sum(1 for c in farm.calls if c[1] == "/start") == 1
    lazy.close()
    assert farm.calls[-1][:2] == ("POST", "/stop")


def test_https_transport_leaves_adb_closed():
    farm = FakeFarm()
    power = PhonePower(phone(farm), 30, use_adb=False)
    with power as address:
        assert address is None and power.running
    assert not any(path == "/adb" for _, path, _ in farm.calls)
    assert farm.status == "stopped"
