"""Builds the real external clients from settings. Tests replace `build_agent`."""

from __future__ import annotations

from app.config import get_settings
from app.db import session_factory
from app.services.claude import ClaudeResearchBrain
from app.services.device import AdbDeviceController
from app.services.devicefarm import DeviceFarmPhone, DeviceFarmRestController, FallbackDeviceController, PhonePower
from app.services.youtube import YouTubeDataAPI


def devicefarm_enabled() -> bool:
    s = get_settings()
    return bool(s.devicefarm_api_key and s.devicefarm_phone_id)


def build_phone_power(phone_id: str | None = None) -> PhonePower | None:
    """Start/stop wrapper for a DeviceFarm phone (default: DEVICEFARM_PHONE_ID),
    or None when not configured."""
    s = get_settings()
    if not devicefarm_enabled():
        return None
    phone = DeviceFarmPhone(s.devicefarm_api_key or "", phone_id or s.devicefarm_phone_id or "", s.devicefarm_api_url)
    return PhonePower(phone, s.devicefarm_max_minutes, use_adb=s.devicefarm_transport.lower() == "adb")


def list_phones() -> list[dict]:
    """The DeviceFarm account's phones (id, name, brand, model, android, status)."""
    from app.services.devicefarm import list_phones as _list

    s = get_settings()
    return _list(s.devicefarm_api_key or "", s.devicefarm_api_url)


def build_device(address: str | None = None) -> AdbDeviceController | None:
    s = get_settings()
    address = address or s.device_adb_address
    if not address:
        return None
    return AdbDeviceController(
        address=address,
        adb_path=s.adb_path,
        login_command=s.device_adb_login_command,
        youtube_package=s.device_youtube_package,
        timeout_s=s.device_command_timeout_s,
    )


def build_fallback_device(address: str | None, on_switch=None, phone_id: str | None = None):
    """DeviceFarm power mode: ADB at `address` first, DeviceFarm's HTTPS API
    if ADB cannot connect (or there is no address)."""
    s = get_settings()
    phone = DeviceFarmPhone(s.devicefarm_api_key or "", phone_id or s.devicefarm_phone_id or "", s.devicefarm_api_url)
    rest = DeviceFarmRestController(phone, youtube_package=s.device_youtube_package)
    use_adb = bool(address) and s.devicefarm_transport.lower() == "adb"
    return FallbackDeviceController(build_device(address) if use_adb else None, rest, on_switch=on_switch)


from app.services.nexlev import NexLevAPI, NexLevYouTube  # noqa: E402


def _youtube(s):
    """NexLev does search, video details, comments and transcripts when a key is
    set; the YouTube Data API is the fallback (and posts approved comments)."""
    api = YouTubeDataAPI(s.youtube_api_key or "", s.youtube_region_code, s.youtube_relevance_language)
    if s.nexlev_api_key:
        return NexLevYouTube(NexLevAPI(s.nexlev_api_key, s.nexlev_api_url), fallback=api)
    return api

def build_agent(device_address: str | None = None, static_device: bool = True, device=None):
    """static_device=False: use only device_address (DeviceFarm power mode),
    never the fixed DEVICE_ADB_ADDRESS, whose port changes between boots."""
    from app.agent.research import ResearchAgent

    s = get_settings()
    return ResearchAgent(
        session_maker=session_factory(),
        youtube=_youtube(s),
        brain=ClaudeResearchBrain(model=s.claude_model, effort=s.claude_effort, server_fallbacks=s.claude_server_fallbacks),
        device=_publishing(device if device is not None else (
            build_device(device_address) if (device_address or static_device) else None)),
        transcript_provider=s.transcript_provider,
        nexlev=NexLevAPI(s.nexlev_api_key, s.nexlev_api_url) if s.nexlev_api_key else None,
    )


def _publishing(device):
    from app.services.live_screen import PublishingDevice

    return PublishingDevice(device) if device is not None else None
