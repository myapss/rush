"""Which DeviceFarm phones exist, which are busy, and claiming one for a run.

Each run holds a Redis lock on the phone it uses (``research:phone-lock:<id>``),
so two runs never share a phone. A campaign either names a phone or takes any
free one. "Free" means: not locked by another run here. Stopped phones are
preferred; a phone that is already on is restarted by the run (PhonePower).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

import redis

log = logging.getLogger(__name__)

PHONE_LOCK = "research:phone-lock:{}"
PHONE_LOCK_PREFIX = "research:phone-lock:"
CLAIM_MUTEX = "research:phone-claim"
CACHE_KEY = "research:phones"
CACHE_TTL_S = 24 * 3600
# Lock name when there is no DeviceFarm (one fixed ADB phone).
FIXED_PHONE = "fixed"


def busy_phone_ids(r: redis.Redis) -> set[str]:
    return {k.decode()[len(PHONE_LOCK_PREFIX):] if isinstance(k, bytes) else k[len(PHONE_LOCK_PREFIX):]
            for k in r.scan_iter(PHONE_LOCK_PREFIX + "*")}


def known_phones(r: redis.Redis, fetch) -> tuple[list[dict], str | None]:
    """(phones, error). Asks DeviceFarm (`fetch`), keeps the answer in Redis,
    and falls back to the last answer when DeviceFarm can't be reached."""
    try:
        phones = fetch()
    except Exception as exc:  # noqa: BLE001 - reported to the caller
        cached = r.get(CACHE_KEY)
        return (json.loads(cached) if cached else []), str(exc)
    r.set(CACHE_KEY, json.dumps(phones), ex=CACHE_TTL_S)
    return phones, None


@dataclass
class Claim:
    phone_id: str | None  # None: no DeviceFarm phone (fixed ADB device)
    lock: object
    name: str = ""

    def release(self) -> None:
        try:
            self.lock.release()
        except redis.exceptions.LockError:
            pass


def claim_phone(
    r: redis.Redis,
    *,
    wanted: str | None,
    default_id: str | None,
    fetch,
    max_parallel: int,
    timeout_s: int,
) -> tuple[Claim | None, str]:
    """Lock a phone for one run. Returns (claim, "") or (None, why not).

    wanted: the campaign's chosen phone, or None for any free phone.
    default_id: DEVICEFARM_PHONE_ID, tried first among free phones; None
    when DeviceFarm is not used (then the one fixed phone is locked).
    """
    mutex = r.lock(CLAIM_MUTEX, timeout=30, blocking_timeout=30)
    if not mutex.acquire():
        return None, "another run is choosing a phone"
    try:
        busy = busy_phone_ids(r)
        if len(busy) >= max(1, max_parallel):
            return None, "another run is still in progress"
        if default_id is None:
            candidates = [(FIXED_PHONE, "the phone")]
        elif wanted:
            phones, _ = known_phones(r, fetch)
            name = next((p.get("name") for p in phones if p["id"] == wanted), None)
            if wanted in busy:
                return None, f"{name or 'the chosen phone'} is in use by another run"
            candidates = [(wanted, name or wanted)]
        else:
            phones, error = known_phones(r, fetch)
            if error and not phones:
                candidates = [(default_id, "the default phone")]
            else:
                free = [p for p in phones if p["id"] not in busy]
                # Stopped phones first, then the default phone first.
                free.sort(key=lambda p: (p.get("status") not in ("stopped", None), p["id"] != default_id))
                if not free:
                    return None, "no phone is free (all are in use by other runs)"
                candidates = [(p["id"], p.get("name") or p["id"]) for p in free]
        for phone_id, name in candidates:
            lock = r.lock(PHONE_LOCK.format(phone_id), timeout=timeout_s, blocking=False)
            if lock.acquire():
                return Claim(None if phone_id == FIXED_PHONE else phone_id, lock, name), ""
        return None, "the phone is in use by another run"
    finally:
        try:
            mutex.release()
        except redis.exceptions.LockError:
            pass
