import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

TEST_DB = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg://research:research@localhost:5432/research_test"
)
os.environ["DATABASE_URL"] = TEST_DB
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/15")
os.environ.pop("API_AUTH_TOKEN", None)
os.environ["DEVICE_ADB_ADDRESS"] = "host:5555"

from sqlalchemy import text  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import get_engine, reset_engine, session_factory  # noqa: E402

from tests.fakes import Clock, FakeBrain, FakeDevice, FakeYouTube  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session", autouse=True)
def _migrate():
    get_settings.cache_clear()
    reset_engine()
    env = {**os.environ, "DATABASE_URL": TEST_DB}
    subprocess.run([sys.executable, "-m", "alembic", "downgrade", "base"], cwd=BACKEND, env=env, check=True,
                   capture_output=True)
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=BACKEND, env=env, check=True,
                   capture_output=True)
    yield


@pytest.fixture(autouse=True)
def _clean_db():
    engine = get_engine()
    with engine.begin() as conn:
        conn.execute(text(
            "TRUNCATE activity_logs, comment_drafts, video_analyses, discovered_videos, research_sessions, "
            "agent_settings, sample_videos, research_campaigns, device_connections, users, nexlev_connections "
            "RESTART IDENTITY CASCADE"
        ))
    yield


@pytest.fixture
def clock():
    # A Wednesday, 10:00 UTC — inside default operating hours (08-22 UTC).
    return Clock(datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc))


@pytest.fixture
def fakes():
    return {"youtube": FakeYouTube(), "brain": FakeBrain(), "device": FakeDevice()}


@pytest.fixture
def agent(fakes, clock):
    from app.agent.research import ResearchAgent

    return ResearchAgent(
        session_maker=session_factory(),
        youtube=fakes["youtube"],
        brain=fakes["brain"],
        device=fakes["device"],
        now=clock,
        sleep=lambda s: None,
    )


class SyncDispatcher:
    def __init__(self, agent):
        self.agent = agent
        self.sessions: list[tuple[int, str]] = []
        self.run_sessions_inline = True

    def analyse_sample(self, sample_id: int) -> None:
        self.agent.analyse_sample(sample_id)

    def run_session(self, campaign_id: int, trigger: str) -> None:
        self.sessions.append((campaign_id, trigger))
        if self.run_sessions_inline:
            self.agent.run_session(campaign_id, trigger)

    def check_device(self) -> str:
        return "connected"


@pytest.fixture
def dispatcher(agent):
    return SyncDispatcher(agent)


@pytest.fixture
def client(dispatcher, clock, monkeypatch):
    from fastapi.testclient import TestClient

    import app.api.routes as routes
    from app.api.deps import get_dispatcher
    from app.main import create_app

    monkeypatch.setattr(routes, "utcnow", clock)
    application = create_app()
    application.dependency_overrides[get_dispatcher] = lambda: dispatcher
    with TestClient(application) as c:
        yield c
