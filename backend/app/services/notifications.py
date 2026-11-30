"""Shared persisted activity notifications derived from backend events."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import Notification


def create_notification(db: Session, *, event_key: str, notification_type: str, title: str,
                        message: str, severity: str = "info", project_id: int | None = None,
                        deployment_id: int | None = None, approval_id: int | None = None) -> Notification:
    existing = db.query(Notification).filter(Notification.event_key == event_key).first()
    if existing:
        return existing
    row = Notification(event_key=event_key[:255], notification_type=notification_type[:60],
                       title=title[:255], message=message[:2000], severity=severity[:20],
                       project_id=project_id, deployment_id=deployment_id, approval_id=approval_id)
    try:
        # The unique event key also protects the check/insert race when two
        # worker/API events arrive together; isolate that conflict to a savepoint.
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        existing = db.query(Notification).filter(Notification.event_key == event_key[:255]).first()
        if existing is not None:
            return existing
        raise
    return row


def notification_payload(row: Notification) -> dict:
    return {"id": row.id, "type": row.notification_type, "severity": row.severity,
            "title": row.title, "message": row.message, "project_id": row.project_id,
            "deployment_id": row.deployment_id, "approval_id": row.approval_id,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "read_at": row.read_at.isoformat() if row.read_at else None}


def mark_read(db: Session, row: Notification) -> Notification:
    if row.read_at is None:
        row.read_at = datetime.now(timezone.utc)
    return row
