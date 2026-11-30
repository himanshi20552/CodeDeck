from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.notifications import clear_read_notifications, list_notifications, read_all_notifications, read_notification
from app.db.database import Base
from app.db.models import Notification
from app.services.notifications import create_notification

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def test_notification_events_are_deduplicated_and_read_state_persists():
    db = Session()
    first = create_notification(db, event_key="approval:10:requested", notification_type="approval_requested",
                                title="Release approval requested", message="demo is ready")
    db.commit()
    duplicate = create_notification(db, event_key="approval:10:requested", notification_type="approval_requested",
                                    title="Release approval requested", message="duplicate event")
    db.commit()
    assert duplicate.id == first.id
    listing = list_notifications(unread_only=False, limit=20, db=db)
    assert listing["unread_count"] == 1
    assert len(listing["items"]) == 1
    read = read_notification(first.id, db)
    assert read["read_at"] is not None
    assert list_notifications(unread_only=True, limit=20, db=db)["items"] == []
    second = Notification(event_key="deployment:7:failed", notification_type="deployment_failed",
                          severity="critical", title="Deployment failed", message="rollout failed")
    db.add(second); db.commit()
    assert read_all_notifications(db)["marked_read"] == 1
    assert list_notifications(unread_only=True, limit=20, db=db)["unread_count"] == 0
    db.close()


def test_clear_read_notifications_keeps_unread_items():
    db = Session()
    read = Notification(event_key="read-copy", notification_type="deployment_failed", severity="warning", title="Read", message="old")
    unread = Notification(event_key="unread-copy", notification_type="approval_requested", severity="info", title="Unread", message="new")
    db.add_all([read, unread]); db.commit()
    read_notification(read.id, db)

    assert clear_read_notifications(db)["cleared"] >= 1
    listing = list_notifications(unread_only=False, limit=20, db=db)
    assert any(item["id"] == unread.id for item in listing["items"])
    assert all(item["id"] != read.id for item in listing["items"])
    db.close()
