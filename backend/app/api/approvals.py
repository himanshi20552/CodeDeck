"""Backend-only release approval API for a separately authenticated manager client."""
from __future__ import annotations

import hmac

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.database import get_db
from app.db.models import Deployment, Project, ReleaseApproval, ReleaseApprovalEvent
from app.services.pipeline import upsert_step
from app.services.notifications import create_notification
from app.services.release_approvals import decide_release, expire_pending_approvals, request_release_approval

router = APIRouter(prefix="/api", tags=["release-approvals"])


class ApprovalRequest(BaseModel):
    staging_deployment_id: int = Field(gt=0)


class DecisionRequest(BaseModel):
    comments: str | None = Field(default=None, max_length=4000)


def _demo_mode_enabled() -> bool:
    return settings.release_approval_demo_mode and settings.codedeck_environment == "development"


def _manager_read_auth(authorization: str | None) -> str:
    if settings.release_approval_demo_mode:
        if not _demo_mode_enabled():
            raise HTTPException(status_code=503, detail="Approval demo mode is blocked unless CODEDECK_ENV=development")
        return "demo"
    expected = settings.release_approval_token
    supplied = ""
    if authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer":
            supplied = value.strip()
    if not expected:
        raise HTTPException(status_code=503, detail="Release approval requires configured authentication or the explicitly enabled local development demo mode")
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="Release approval authentication failed")
    return "token"


def _manager_decision_auth(authorization: str | None, identity: str | None) -> tuple[str, bool]:
    mode = _manager_read_auth(authorization)
    if mode == "demo":
        return "Demo Manager (demo)", True
    actor = (identity or "").strip()
    if len(actor) < 2 or len(actor) > 255:
        raise HTTPException(status_code=422, detail="X-Approver-Identity must contain 2–255 characters")
    return actor, False


def _deployment_summary(row: Deployment | None) -> dict | None:
    if row is None:
        return None
    details = row.details if isinstance(row.details, dict) else {}
    result = details.get("result") if isinstance(details.get("result"), dict) else {}
    return {"id": row.id, "environment": row.environment, "version": row.version, "status": row.status,
            "deployment_type": row.deployment_type, "created_at": row.created_at.isoformat() if row.created_at else None,
            "image": details.get("image") or result.get("image"), "namespace": details.get("namespace"),
            "smoke_test": details.get("smoke") or details.get("smoke_test") or result.get("smoke"),
            "failure_reason": details.get("failure_reason") or details.get("error")}


def _approval_detail(db: Session, approval: ReleaseApproval) -> dict:
    project = db.get(Project, approval.project_id)
    staging = db.get(Deployment, approval.staging_deployment_id) if approval.staging_deployment_id else None
    production = db.get(Deployment, approval.production_deployment_id) if approval.production_deployment_id else None
    events = db.query(ReleaseApprovalEvent).filter(ReleaseApprovalEvent.approval_id == approval.id).order_by(ReleaseApprovalEvent.id.asc()).all()
    demo_mode = any(bool((event.details or {}).get("demo_mode")) for event in events)
    if approval.decision is None and _demo_mode_enabled():
        demo_mode = True
    return {"id": approval.id, "project_id": approval.project_id,
            "project": {"id": project.id, "name": project.repository_name, "repository_url": project.repository_url} if project else None,
            "status": approval.status, "release_version": approval.release_version, "branch": approval.branch,
            "commit_id": approval.commit_id, "commit_message": approval.commit_message,
            "requested_by": approval.requested_by, "requester_identity_verified": approval.requester_identity_verified,
            "requested_at": approval.requested_at.isoformat() if approval.requested_at else None,
            "approver_identity": approval.approver_identity, "approver_identity_verified": approval.approver_identity_verified,
            "decision": approval.decision, "decision_timestamp": approval.decision_timestamp.isoformat() if approval.decision_timestamp else None,
            "comments": approval.comments, "summary": approval.release_summary or {}, "demo_mode": demo_mode,
            "staging_deployment": _deployment_summary(staging), "production_deployment": _deployment_summary(production),
            "events": [{"id": event.id, "event_type": event.event_type, "from_status": event.from_status,
                        "to_status": event.to_status, "actor_identity": event.actor_identity,
                        "actor_identity_verified": event.actor_identity_verified,
                        "occurred_at": event.occurred_at.isoformat(), "comments": event.comments,
                        "details": event.details or {}} for event in events]}


def _ensure_production_available() -> None:
    if settings.deployment_target == "remote" and (not settings.remote_worker_url or not settings.remote_worker_token):
        raise HTTPException(status_code=503, detail="Remote production rollout requires the EC2 worker URL and token")


@router.post("/projects/{project_id}/approvals", status_code=201)
def submit_approval_request(project_id: int, body: ApprovalRequest,
                            requester_identity: str | None = Header(default=None, alias="X-Requester-Identity"),
                            db: Session = Depends(get_db)):
    if expire_pending_approvals(db):
        db.commit()
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    staging = db.get(Deployment, body.staging_deployment_id)
    if staging is None or staging.project_id != project_id or staging.deployment_type not in {"staging", "remote_staging"}:
        raise HTTPException(status_code=404, detail="CodeDeck staging deployment not found")
    active = db.query(ReleaseApproval).filter(ReleaseApproval.project_id == project_id,
                                               ReleaseApproval.status.in_(["Awaiting Approval", "Approved", "Production Deploying"])).first()
    if active and active.staging_deployment_id != staging.id:
        raise HTTPException(status_code=409, detail=f"Release {active.id} is already {active.status.lower()}")
    try:
        approval, created = request_release_approval(db, project, staging, requester_identity)
        if created:
            create_notification(db, event_key=f"approval:{approval.id}:requested", notification_type="approval_requested",
                                title="Release approval requested",
                                message=f"{project.repository_name} is ready for manager review.",
                                project_id=project.id, deployment_id=staging.id, approval_id=approval.id)
        db.commit()
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.refresh(approval)
    response = _approval_detail(db, approval)
    response["created"] = created
    return response


@router.get("/approvals/pending")
def list_pending_approvals(authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    mode = _manager_read_auth(authorization)
    if expire_pending_approvals(db):
        db.commit()
    rows = db.query(ReleaseApproval).filter(ReleaseApproval.status == "Awaiting Approval").order_by(ReleaseApproval.requested_at.asc(), ReleaseApproval.id.asc()).all()
    return {"items": [_approval_detail(db, row) for row in rows], "count": len(rows), "mode": mode}


@router.get("/approvals/history")
def approval_history(project_id: int | None = None, limit: int = Query(default=100, ge=1, le=500),
                     authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    mode = _manager_read_auth(authorization)
    if expire_pending_approvals(db):
        db.commit()
    query = db.query(ReleaseApproval)
    if project_id is not None:
        query = query.filter(ReleaseApproval.project_id == project_id)
    rows = query.order_by(ReleaseApproval.created_at.desc(), ReleaseApproval.id.desc()).limit(limit).all()
    return {"items": [_approval_detail(db, row) for row in rows], "count": len(rows), "mode": mode}


@router.get("/projects/{project_id}/release-status")
def project_release_status(project_id: int, limit: int = Query(default=50, ge=1, le=100), db: Session = Depends(get_db)):
    """Developer-safe release state for the web workspace.

    This deliberately omits manager identity, comments, and the manager API's
    detailed release summary. Decisions remain authenticated in the dedicated
    approval endpoints, while developers can still see a production gate move
    from awaiting approval to approved after the mobile manager acts.
    """
    if db.get(Project, project_id) is None:
        raise HTTPException(status_code=404, detail="Project not found")
    # FastAPI resolves Query to an int at runtime; preserving a plain fallback
    # also keeps this read-only endpoint directly testable.
    limit_value = limit if isinstance(limit, int) else 50
    rows = db.query(ReleaseApproval).filter(ReleaseApproval.project_id == project_id).order_by(
        ReleaseApproval.created_at.desc(), ReleaseApproval.id.desc()
    ).limit(limit_value).all()
    return {"items": [{
        "id": row.id, "project_id": row.project_id, "status": row.status,
        "decision": row.decision, "requested_at": row.requested_at.isoformat() if row.requested_at else None,
        "decision_timestamp": row.decision_timestamp.isoformat() if row.decision_timestamp else None,
        "staging_deployment": _deployment_summary(db.get(Deployment, row.staging_deployment_id)) if row.staging_deployment_id else None,
        "production_deployment": _deployment_summary(db.get(Deployment, row.production_deployment_id)) if row.production_deployment_id else None,
    } for row in rows], "count": len(rows)}


@router.get("/approvals/{approval_id}")
def get_approval(approval_id: int, authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    _manager_read_auth(authorization)
    if expire_pending_approvals(db):
        db.commit()
    approval = db.get(ReleaseApproval, approval_id)
    if approval is None:
        raise HTTPException(status_code=404, detail="Approval request not found")
    return _approval_detail(db, approval)


def _decision(approval_id: int, decision: str, body: DecisionRequest, background_tasks: BackgroundTasks,
              authorization: str | None, approver_identity: str | None, db: Session) -> dict:
    actor, demo_mode = _manager_decision_auth(authorization, approver_identity)
    if expire_pending_approvals(db):
        db.commit()
    approval = db.query(ReleaseApproval).filter(ReleaseApproval.id == approval_id).with_for_update().first()
    if approval is None:
        raise HTTPException(status_code=404, detail="Approval request not found")
    if decision == "approved":
        if not demo_mode:
            _ensure_production_available()
            if settings.deployment_target == "remote":
                # Validate the staged artifact before recording an approval or
                # transitioning the release into Production Deploying.
                from app.api.deployments import validate_remote_production_candidate
                validate_remote_production_candidate(db, approval)
    if decision == "rejected" and not (body.comments and body.comments.strip()):
        raise HTTPException(status_code=422, detail="A reason is required to reject a release")
    try:
        approval = decide_release(db, approval_id, decision=decision, approver_identity=actor, comments=body.comments, demo_mode=demo_mode)
        project = db.get(Project, approval.project_id)
        if demo_mode:
            # Demo approval is a persisted review decision only. No Kubernetes
            # or worker operation is enqueued from the unauthenticated demo.
            if project:
                project.status = "release_approved" if decision == "approved" else "release_rejected"
            upsert_step(db, approval.project_id, "Production", "skipped" if decision == "approved" else "warning",
                        result="Demo approval recorded; production promotion was not started" if decision == "approved"
                        else "Release rejected in demo mode; production deployment was not started")
        elif decision == "approved":
            if project:
                # The staged candidate remains available, but the project now
                # has a distinct release state. This prevents the UI from
                # presenting a completed staging release as merely "staging
                # healthy" after a manager has approved it.
                project.status = "release_approved"
            upsert_step(db, approval.project_id, "Production", "pending", result=f"Release approved by {actor}; awaiting production initiation")
        else:
            if project:
                project.status = "release_rejected"
            upsert_step(db, approval.project_id, "Production", "warning", result="Release rejected; no production deployment was started")
        create_notification(db, event_key=f"approval:{approval.id}:{decision}",
                            notification_type=f"release_{decision}",
                            title="Release approved" if decision == "approved" else "Release rejected",
                            message=(f"{project.repository_name if project else 'Release'} was approved by {actor}." if decision == "approved"
                                     else f"{project.repository_name if project else 'Release'} was rejected: {body.comments.strip()}"),
                            severity="info" if decision == "approved" else "warning",
                            project_id=approval.project_id, deployment_id=approval.staging_deployment_id,
                            approval_id=approval.id)
        db.commit()
    except LookupError as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except HTTPException:
        db.rollback()
        raise
    db.refresh(approval)
    response = _approval_detail(db, approval)
    response["demo_mode"] = demo_mode
    return response


@router.post("/approvals/{approval_id}/approve")
def approve_release(approval_id: int, background_tasks: BackgroundTasks, body: DecisionRequest = DecisionRequest(),
                    authorization: str | None = Header(default=None),
                    approver_identity: str | None = Header(default=None, alias="X-Approver-Identity"),
                    db: Session = Depends(get_db)):
    return _decision(approval_id, "approved", body, background_tasks, authorization, approver_identity, db)


@router.post("/approvals/{approval_id}/reject")
def reject_release(approval_id: int, background_tasks: BackgroundTasks, body: DecisionRequest = DecisionRequest(),
                   authorization: str | None = Header(default=None),
                   approver_identity: str | None = Header(default=None, alias="X-Approver-Identity"),
                   db: Session = Depends(get_db)):
    return _decision(approval_id, "rejected", body, background_tasks, authorization, approver_identity, db)
