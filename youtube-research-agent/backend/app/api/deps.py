from __future__ import annotations

import logging
import secrets
from typing import Protocol

from fastapi import Header, HTTPException, status

from app.config import get_settings

log = logging.getLogger(__name__)


def require_token(authorization: str | None = Header(default=None)) -> None:
    token = get_settings().api_auth_token
    if not token:
        return
    expected = f"Bearer {token}"
    if not authorization or not secrets.compare_digest(authorization, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or missing API token")


class Dispatcher(Protocol):
    def analyse_sample(self, sample_id: int) -> None: ...

    def run_session(self, campaign_id: int, trigger: str) -> None: ...

    def check_device(self) -> str: ...


class CeleryDispatcher:
    """Enqueues work on Celery. If the broker is unreachable the request still
    succeeds: pending samples and due sessions are picked up by the scheduler
    tick once the queue is back."""

    def _send(self, task, *args) -> None:
        try:
            task.delay(*args)
        except Exception:  # broker down; the scheduler will catch up
            log.exception("Could not enqueue %s%s; it will be retried by the scheduler", task.name, args)

    def analyse_sample(self, sample_id: int) -> None:
        from app.worker import analyse_sample

        self._send(analyse_sample, sample_id)

    def run_session(self, campaign_id: int, trigger: str) -> None:
        from app.worker import run_research_session

        self._send(run_research_session, campaign_id, trigger)

    def check_device(self) -> str:
        from app.worker import check_device

        return check_device(connect=True)


_dispatcher: Dispatcher = CeleryDispatcher()


def get_dispatcher() -> Dispatcher:
    return _dispatcher
