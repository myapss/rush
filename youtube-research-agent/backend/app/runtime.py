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


def nexlev_redirect_uri(s) -> str:
    return s.public_dashboard_url.rstrip("/") + "/api/nexlev/oauth/callback"


def build_nexlev(s):
    """NexLev MCP when the dashboard's NexLev sign-in is connected (the
    account's MCP limits), else the REST API with NEXLEV_API_KEY (the key's
    monthly quota), else None."""
    try:
        from sqlalchemy import select

        from app.models import NexLevConnection
        from app.services.crypto import SecretBox
        from app.services.nexlev_mcp import NexLevMCP, NexLevOAuth, StoredNexLevTokens

        sm = session_factory()
        with sm() as db:
            connected = db.scalar(select(NexLevConnection.id).where(
                NexLevConnection.refresh_token_encrypted.is_not(None)))
        if connected and s.token_encryption_key:
            oauth = NexLevOAuth(s.nexlev_api_url, nexlev_redirect_uri(s), s.token_encryption_key)
            return NexLevMCP(StoredNexLevTokens(sm, oauth, SecretBox(s.token_encryption_key), lock=_refresh_lock),
                             s.nexlev_api_url)
    except Exception:  # noqa: BLE001 - fall back to the key (or YouTube) rather than fail the run
        import logging

        logging.getLogger(__name__).exception("NexLev MCP unavailable")
    if s.nexlev_api_key:
        return NexLevAPI(s.nexlev_api_key, s.nexlev_api_url)
    return None


def _refresh_lock():
    import redis

    return redis.Redis.from_url(get_settings().redis_url).lock("nexlev:token-refresh", timeout=60,
                                                               blocking_timeout=60)


def _youtube(s, nexlev=None):
    """NexLev does search, video details, comments and transcripts when it is
    connected; the YouTube Data API is the fallback (and posts approved comments)."""
    api = YouTubeDataAPI(s.youtube_api_key or "", s.youtube_region_code, s.youtube_relevance_language)
    if nexlev is not None:
        return NexLevYouTube(nexlev, fallback=api)
    return api

def build_agent(device_address: str | None = None, static_device: bool = True, device=None):
    """static_device=False: use only device_address (DeviceFarm power mode),
    never the fixed DEVICE_ADB_ADDRESS, whose port changes between boots."""
    from app.agent.research import ResearchAgent

    s = get_settings()
    nexlev = build_nexlev(s)  # one client: its calls and MCP session are shared
    return ResearchAgent(
        session_maker=session_factory(),
        youtube=_youtube(s, nexlev),
        brain=ClaudeResearchBrain(model=s.claude_model, effort=s.claude_effort, server_fallbacks=s.claude_server_fallbacks),
        device=_publishing(device if device is not None else (
            build_device(device_address) if (device_address or static_device) else None)),
        transcript_provider=s.transcript_provider,
        nexlev=nexlev,
    )


def _publishing(device):
    from app.services.live_screen import PublishingDevice

    return PublishingDevice(device) if device is not None else None
