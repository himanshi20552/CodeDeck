from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.db.models import Notification
from app.services.notifications import mark_read, notification_payload

router = APIRouter(prefix="/api/notifications", tags=["notifications"])


@router.get("")
def list_notifications(unread_only: bool = False, limit: int = Query(default=100, ge=1, le=500),
                       db: Session = Depends(get_db)):
    unread = db.query(Notification).filter(Notification.read_at.is_(None)).count()
    query = db.query(Notification)
    if unread_only:
        query = query.filter(Notification.read_at.is_(None))
    rows = query.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit).all()
    return {"items": [notification_payload(row) for row in rows], "unread_count": unread}


@router.post("/{notification_id}/read")
def read_notification(notification_id: int, db: Session = Depends(get_db)):
    row = db.get(Notification, notification_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Notification not found")
    mark_read(db, row)
    db.commit()
    db.refresh(row)
    return notification_payload(row)


@router.post("/read-all")
def read_all_notifications(db: Session = Depends(get_db)):
    now = datetime.now(timezone.utc)
    changed = db.query(Notification).filter(Notification.read_at.is_(None)).update(
        {Notification.read_at: now}, synchronize_session=False)
    db.commit()
    return {"marked_read": changed, "read_at": now.isoformat()}


@router.delete("/read")
def clear_read_notifications(db: Session = Depends(get_db)):
    """Clear dismissed notification copies while retaining release/deployment audit records."""
    removed = db.query(Notification).filter(Notification.read_at.is_not(None)).delete(
        synchronize_session=False
    )
    db.commit()
    return {"cleared": removed}
