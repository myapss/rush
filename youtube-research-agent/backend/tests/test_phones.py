"""Choosing a phone per run, running several campaigns at once, and
installing YouTube on a phone that lacks it."""

import redis
import pytest

from app.config import get_settings
from app.services import phones
from app.services.devicefarm import LazyPhoneDevice
from tests.test_workflow import create

PHONES = [
    {"id": "p1", "name": "Phone 1", "status": "stopped"},
    {"id": "p2", "name": "Phone 2", "status": "stopped"},
    {"id": "p3", "name": "Phone 3", "status": "running"},  # left on: a run restarts it
]


@pytest.fixture
def r():
    client = redis.Redis.from_url(get_settings().redis_url)

    def clean():
        for key in list(client.scan_iter(phones.PHONE_LOCK_PREFIX + "*")) + [phones.CACHE_KEY, phones.CLAIM_MUTEX]:
            client.delete(key)
        for key in client.scan_iter("research:queued:*"):
            client.delete(key)

    clean()
    yield client
    clean()


def claim(r, wanted=None, max_parallel=10, fetch=lambda: PHONES, default="p1"):
    return phones.claim_phone(r, wanted=wanted, default_id=default, fetch=fetch,
                              max_parallel=max_parallel, timeout_s=60)


def test_runs_take_different_free_phones_stopped_ones_first(r):
    a, _ = claim(r)
    b, _ = claim(r)
    c, _ = claim(r)
    d, why = claim(r)
    # default phone first, then other stopped phones, then the running one (it gets restarted)
    assert (a.phone_id, b.phone_id, c.phone_id) == ("p1", "p2", "p3")
    assert d is None and "no phone is free" in why
    a.release()
    again, _ = claim(r)
    assert again.phone_id == "p1"


def test_a_campaign_can_choose_its_phone(r):
    got, _ = claim(r, wanted="p2")
    assert got.phone_id == "p2" and got.name == "Phone 2"
    busy, why = claim(r, wanted="p2")
    assert busy is None and "Phone 2 is in use" in why


def test_parallel_limit(r):
    first, _ = claim(r, max_parallel=1)
    second, why = claim(r, max_parallel=1)
    assert first and second is None and "in progress" in why


def test_phone_list_falls_back_to_last_known_list(r):
    def down():
        raise RuntimeError("DeviceFarm unreachable")

    assert phones.known_phones(r, lambda: PHONES) == (PHONES, None)
    listed, error = phones.known_phones(r, down)
    assert listed == PHONES and "unreachable" in error


def test_without_devicefarm_the_one_fixed_phone_is_locked(r):
    a, _ = claim(r, default=None)
    b, why = claim(r, default=None)
    assert a.phone_id is None and b is None


def test_scheduler_starts_one_run_per_free_slot(client, monkeypatch, r):
    from app import worker

    ids = [create(client) for _ in range(3)]
    queued = []
    monkeypatch.setattr(worker.settings, "max_parallel_runs", 2)
    monkeypatch.setattr(worker, "campaigns_due", lambda db, now, max_parallel=1: ids)
    monkeypatch.setattr(worker.run_research_session, "delay", lambda *a: queued.append(a[0]))

    assert worker.scheduler_tick.run() == ids[:2]
    assert worker.scheduler_tick.run() == []  # both slots taken by queued runs
    assert queued == ids[:2]


def test_campaign_phone_setting_round_trip(client):
    cid = create(client)
    assert client.get(f"/api/campaigns/{cid}/settings").json()["phone_id"] is None
    assert client.put(f"/api/campaigns/{cid}/settings", json={"phone_id": "p2"}).json()["phone_id"] == "p2"
    # "" = back to any free phone
    assert client.put(f"/api/campaigns/{cid}/settings", json={"phone_id": ""}).json()["phone_id"] is None
    assert client.put(f"/api/campaigns/{cid}/settings", json={"phone_id": "bad id!"}).status_code == 422


def test_phone_list_endpoint_marks_phones_in_use(client, r):
    import json

    r.set(phones.CACHE_KEY, json.dumps(PHONES))
    r.set(phones.PHONE_LOCK.format("p2"), "run")
    body = client.get("/api/phones").json()
    assert [(p["name"], p["in_use_by_run"]) for p in body["phones"]] == [
        ("Phone 1", False), ("Phone 2", True), ("Phone 3", False)]


class _Phone:
    phone_id = "p2"

    def __init__(self):
        self.installed = []

    def install_app(self, app_id):
        self.installed.append(app_id)


class _Power:
    def __init__(self):
        self.phone = _Phone()
        self.running = True
        self.error = None

    def __enter__(self):
        return None

    def __exit__(self, *a):
        pass


class _Device:
    def __init__(self, has):
        self.checks = list(has)

    def has_package(self, package):
        return self.checks.pop(0) if self.checks else True


def test_youtube_is_installed_on_a_phone_without_it():
    power, events = _Power(), []
    dev = LazyPhoneDevice(power, lambda a: _Device([False, False, True]),
                          on_event=lambda e, m, lvl: events.append(m),
                          install=("com.google.android.youtube", "app-123"), sleep=lambda s: None)
    dev._ensure()
    assert power.phone.installed == ["app-123"]
    assert any("installed" in m for m in events)


def test_no_install_when_youtube_is_there():
    power = _Power()
    dev = LazyPhoneDevice(power, lambda a: _Device([True]), install=("com.google.android.youtube", "app-123"),
                          sleep=lambda s: None)
    dev._ensure()
    assert power.phone.installed == []


def test_campaign_created_with_its_settings_and_phone(client):
    defaults = client.get("/api/settings/defaults").json()
    assert defaults["daily_session_limit"] == 12 and defaults["phone_id"] is None
    body = {"niche": "school drama stories", "sample_url": "https://www.youtube.com/watch?v=UF8uR6Z6KLc",
            "settings": {**defaults, "phone_id": "p2", "watch_full_video": True, "daily_session_limit": 30}}
    cid = client.post("/api/campaigns", json=body).json()["id"]
    got = client.get(f"/api/campaigns/{cid}/settings").json()
    assert (got["phone_id"], got["watch_full_video"], got["daily_session_limit"]) == ("p2", True, 30)
    assert got["frames_per_video"] == 4  # untouched default
