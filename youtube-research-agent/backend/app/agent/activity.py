import logging
from typing import Any

from sqlalchemy.orm import Session

from app.models import ActivityLog

log = logging.getLogger("research.activity")


def record(
    db: Session,
    event: str,
    message: str,
    *,
    campaign_id: int | None = None,
    session_id: int | None = None,
    level: str = "info",
    data: dict[str, Any] | None = None,
) -> ActivityLog:
    entry = ActivityLog(
        campaign_id=campaign_id,
        session_id=session_id,
        level=level,
        event=event,
        message=message,
        data=data or {},
    )
    db.add(entry)
    db.flush()
    getattr(log, "warning" if level == "warning" else "error" if level == "error" else "info")(
        "[campaign=%s session=%s] %s: %s", campaign_id, session_id, event, message
    )
    if campaign_id is not None:
        from app.services import progress

        progress.note(campaign_id, message)
    return entry
