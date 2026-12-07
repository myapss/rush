"""Builds the real external clients from settings. Tests replace `build_agent`."""

from __future__ import annotations

from app.config import get_settings
from app.db import session_factory
from app.services.claude import ClaudeResearchBrain
from app.services.device import AdbDeviceController
from app.services.youtube import YouTubeDataAPI


def build_device() -> AdbDeviceController | None:
    s = get_settings()
    if not s.device_adb_address:
        return None
    return AdbDeviceController(
        address=s.device_adb_address,
        adb_path=s.adb_path,
        login_command=s.device_adb_login_command,
        youtube_package=s.device_youtube_package,
        timeout_s=s.device_command_timeout_s,
    )


def build_agent():
    from app.agent.research import ResearchAgent

    s = get_settings()
    return ResearchAgent(
        session_maker=session_factory(),
        youtube=YouTubeDataAPI(s.youtube_api_key or "", s.youtube_region_code, s.youtube_relevance_language),
        brain=ClaudeResearchBrain(model=s.claude_model, effort=s.claude_effort, server_fallbacks=s.claude_server_fallbacks),
        device=build_device(),
        transcript_provider=s.transcript_provider,
    )
