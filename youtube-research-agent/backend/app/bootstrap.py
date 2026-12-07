"""Idempotent setup of the default user and the single device row."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import DeviceConnection, DeviceStatus, User


def ensure_defaults(db: Session) -> User:
    s = get_settings()
    user = db.scalars(select(User).where(User.email == s.default_user_email)).first()
    if user is None:
        user = User(email=s.default_user_email, name=s.default_user_name)
        db.add(user)
        db.flush()
    device = db.scalars(select(DeviceConnection).order_by(DeviceConnection.id)).first()
    if device is None:
        device = DeviceConnection(user_id=user.id, name=s.device_name)
        db.add(device)
    device.adb_address = s.device_adb_address or None
    if not s.device_adb_address:
        device.status = DeviceStatus.NOT_CONFIGURED
    elif device.status == DeviceStatus.NOT_CONFIGURED:
        device.status = DeviceStatus.UNKNOWN
    db.commit()
    return user
