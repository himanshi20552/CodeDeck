"""Authenticated pull API used by the single remote K3s deployment worker."""
from __future__ import annotations

import hmac
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.database import get_db
from app.db.models import Analysis, Deployment, GeneratedFile, Project, ReleaseApproval, WorkerHeartbeat
from app.services.pipeline import upsert_step
from app.services.monitoring import monitoring_service
from app.services.notifications import create_notification
from app.services.failure_explanations import explain_deployment_failure


def _fail_remote_production(db: Session, row: Deployment, reason: str) -> None:
    details = dict(row.details or {})
    details["failure_analysis"] = explain_deployment_failure(reason, details.get("logs"))
    row.details = details
    approval_id = (row.details or {}).get("approval_id")
    approval = db.get(ReleaseApproval, approval_id) if isinstance(approval_id, int) else None
    if approval and approval.status == "Production Deploying":
        from app.services.release_approvals import transition_release
        transition_release(db, approval, "Failed", event_type="production_worker_failed",
                           comments=reason[:4000], details={"worker_job_id": row.id})
    project = db.get(Project, row.project_id)
    if project:
        project.status = "production_failed"
    upsert_step(db, row.project_id, "Production", "failed", error=reason[:4000])
    if isinstance(approval_id, int):
        create_notification(db, event_key=f"production:{row.id}:failed", notification_type="production_failed",
                            title="Production deployment failed", message=reason[:1900], severity="critical",
                            project_id=row.project_id, deployment_id=row.id, approval_id=approval_id)


def _complete_remote_production(db: Session, row: Deployment, update: "Completion", details: dict) -> dict:
    result = update.result if isinstance(update.result, dict) else {}
    production = result.get("production") if isinstance(result.get("production"), dict) else {}
    traffic = result.get("traffic_switch") if isinstance(result.get("traffic_switch"), dict) else {}
    smoke = production.get("smoke") if isinstance(production.get("smoke"), dict) else {}
    traffic_smoke = traffic.get("smoke") if isinstance(traffic.get("smoke"), dict) else {}
    success = update.status == "SUCCEEDED"
    reason = _redact(update.failure_reason or "") if update.failure_reason else None
    if success and (smoke.get("status") not in {"passed", "success", "healthy"}
                    or traffic.get("status") != "healthy"
                    or traffic_smoke.get("status") not in {"passed", "success", "healthy"}):
        success = False
        reason = "Worker did not provide successful production and post-switch smoke verification"
    approval_id = details.get("approval_id")
    approval = db.get(ReleaseApproval, approval_id) if isinstance(approval_id, int) else None
    if approval is None or approval.project_id != row.project_id or approval.status != "Production Deploying" or approval.decision != "approved":
        success = False
        reason = "Production completion no longer matches an approved active release"
    now = datetime.now(timezone.utc).isoformat()
    namespace = production.get("namespace") or details.get("namespace")
    app_name = production.get("app_name")
    green = Deployment(
        project_id=row.project_id, environment="production", version="green",
        status="healthy" if success else "failed", deployment_type="production_green",
        details={**production, "target": "aws-ec2-k3s", "approval_id": approval_id,
                 "source_staging_deployment_id": details.get("source_staging_deployment_id"),
                 "namespace": namespace, "app_name": app_name, "smoke": smoke,
                 "promoted": success, "started_at": details.get("started_at"), "completed_at": now,
                 "failure_reason": None if success else reason},
    )
    db.add(green)
    db.flush()
    if success:
        switch = Deployment(
            project_id=row.project_id, environment="production", version="green", status="healthy",
            deployment_type="traffic_switch",
            details={**traffic, "target": "aws-ec2-k3s", "approval_id": approval_id,
                     "namespace": namespace, "app_name": app_name,
                     "started_at": details.get("started_at"), "completed_at": now},
        )
        db.add(switch)
        db.flush()
        green_details = dict(green.details or {})
        green_details["traffic_switch_deployment_id"] = switch.id
        green.details = green_details
        approval.production_deployment_id = green.id
        from app.services.release_approvals import transition_release
        transition_release(db, approval, "Production Healthy", event_type="production_deployment_healthy",
                           details={"production_deployment_id": green.id, "traffic_switch_deployment_id": switch.id,
                                    "worker_job_id": row.id})
        project = db.get(Project, row.project_id)
        if project:
            project.status = "production_healthy"
        create_notification(db, event_key=f"production:{row.id}:succeeded", notification_type="production_succeeded",
                            title="Production deployment successful",
                            message=f"{production.get('app_name') or 'Application'} is healthy on GREEN and passed post-switch verification.",
                            severity="success", project_id=row.project_id, deployment_id=green.id,
                            approval_id=approval_id)
        upsert_step(db, row.project_id, "Production", "completed", result="Remote GREEN rollout and traffic switch passed smoke verification")
        upsert_step(db, row.project_id, "Completed", "completed", result="Production active on GREEN")
        monitoring_service.process_deployment_outcome(db, green)
    else:
        if not reason:
            reason = "Remote production rollout failed before healthy traffic promotion"
        approval_id = details.get("approval_id")
        approval = db.get(ReleaseApproval, approval_id) if isinstance(approval_id, int) else None
        if approval and approval.status == "Production Deploying":
            from app.services.release_approvals import transition_release
            transition_release(db, approval, "Failed", event_type="production_deployment_failed",
                               comments=reason[:4000], details={"production_deployment_id": green.id,
                                                               "worker_job_id": row.id})
            approval.production_deployment_id = green.id
        project = db.get(Project, row.project_id)
        if project:
            project.status = "production_failed"
        details["failure_analysis"] = explain_deployment_failure(reason, details.get("logs"))
        upsert_step(db, row.project_id, "Production", "failed", error=reason)
        create_notification(db, event_key=f"production:{row.id}:failed", notification_type="production_failed",
                            title="Production deployment failed", message=reason[:1900], severity="critical",
                            project_id=row.project_id, deployment_id=green.id,
                            approval_id=approval_id if isinstance(approval_id, int) else None)
        monitoring_service.process_deployment_outcome(db, green)
    details.pop("worker_payload", None)
    details.update({"result": result, "failure_reason": None if success else reason,
                    "completed_at": now, "production_deployment_id": green.id})
    row.status = "SUCCEEDED" if success else "FAILED"
    row.details = details
    heartbeat = db.get(WorkerHeartbeat, settings.worker_id)
    if heartbeat and (heartbeat.details or {}).get("active_job_id") == row.id:
        heartbeat_details = dict(heartbeat.details or {})
        heartbeat_details.pop("active_job_id", None)
        heartbeat.details = heartbeat_details
    db.commit()
    return {"ok": True}

router = APIRouter(prefix="/api/worker", tags=["deployment-worker"])


def _authenticate(authorization: str | None = Header(default=None)) -> None:
    expected = settings.remote_worker_token
    supplied = authorization.removeprefix("Bearer ") if authorization else ""
    if not expected or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="Worker authentication failed")


class ProgressUpdate(BaseModel):
    status: str = Field(pattern="^(RUNNING|BUILDING|DEPLOYING|VERIFYING)$")
    message: str = Field(min_length=1, max_length=1000)


class Completion(BaseModel):
    status: str = Field(pattern="^(SUCCEEDED|FAILED)$")
    result: dict = Field(default_factory=dict)
    failure_reason: str | None = Field(default=None, max_length=4000)


class Heartbeat(BaseModel):
    worker_id: str = Field(min_length=1, max_length=100)
    details: dict = Field(default_factory=dict)


class WorkspaceUpdate(BaseModel):
    operation: str = Field(min_length=1, max_length=40)
    project_id: int = Field(gt=0)
    status: str | None = Field(default=None, max_length=40)
    name: str | None = Field(default=None, max_length=100)
    result: str | None = Field(default=None, max_length=10000)
    error: str | None = Field(default=None, max_length=10000)
    analysis: dict | None = None
    security_score: int | None = Field(default=None, ge=0, le=100)
    files: dict[str, str] | None = None


class RemoteFileActivity(BaseModel):
    project_id: int = Field(gt=0)
    relative_path: str = Field(min_length=1, max_length=2000)
    event_type: str = Field(pattern="^(created|modified|deleted|moved)$")
    occurred_at: datetime | None = None


def _redact(message: str, max_length: int = 1000) -> str:
    message = re.sub(r"(gh[pousr]_[A-Za-z0-9_]{20,})", "[REDACTED]", message)
    return message[:max_length]


def _fail_stale_worker_job(db: Session, heartbeat_row: WorkerHeartbeat | None) -> None:
    """Release a persisted active job after its worker heartbeat has gone stale."""
    if heartbeat_row is None:
        return
    active_job_id = (heartbeat_row.details or {}).get("active_job_id")
    if not active_job_id:
        return
    last_seen = heartbeat_row.last_seen
    if last_seen is None:
        stale = True
    else:
        if last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=timezone.utc)
        stale_after = max(settings.worker_heartbeat_interval * 3, 60)
        stale = (datetime.now(timezone.utc) - last_seen).total_seconds() > stale_after
    if not stale:
        return
    try:
        interrupted = db.get(Deployment, int(active_job_id))
    except (TypeError, ValueError):
        interrupted = None
    if interrupted and interrupted.status not in {"SUCCEEDED", "FAILED", "CANCELLED"}:
        reason = "Worker heartbeat expired while this deployment was active; retry the deployment."
        details = dict(interrupted.details or {})
        details.pop("worker_payload", None)
        details["failure_reason"] = reason
        details["completed_at"] = datetime.now(timezone.utc).isoformat()
        interrupted.details = details
        interrupted.status = "FAILED"
        if interrupted.deployment_type == "remote_staging":
            from app.services.release_approvals import finish_staging_tracking
            finish_staging_tracking(db, interrupted, success=False, failure_reason=reason)
        project = db.get(Project, interrupted.project_id)
        if project and interrupted.deployment_type == "remote_staging":
            project.status = "staging_failed"
        if interrupted.deployment_type == "remote_production":
            _fail_remote_production(db, interrupted, reason)
        elif interrupted.deployment_type == "remote_analysis":
            project = db.get(Project, interrupted.project_id)
            if project:
                project.status = "failed"
            upsert_step(db, interrupted.project_id, "Repository Analysis", "failed", error=reason)
        elif interrupted.deployment_type == "remote_sync":
            project = db.get(Project, interrupted.project_id)
            if project and project.status == "syncing":
                project.status = details.get("previous_project_status") or "ready"
        if interrupted.deployment_type in {"remote_staging", "remote_cleanup", "remote_production"}:
            monitoring_service.process_deployment_outcome(db, interrupted)
        if interrupted.deployment_type in {"remote_staging", "remote_cleanup"}:
            step_name = "Cleanup" if interrupted.deployment_type == "remote_cleanup" else "Staging"
            upsert_step(db, interrupted.project_id, step_name, "failed", error=reason)
    heartbeat_details = dict(heartbeat_row.details or {})
    heartbeat_details.pop("active_job_id", None)
    heartbeat_row.details = heartbeat_details


@router.post("/heartbeat", dependencies=[Depends(_authenticate)])
def heartbeat(payload: Heartbeat, db: Session = Depends(get_db)):
    row = db.get(WorkerHeartbeat, payload.worker_id)
    if row is None:
        row = WorkerHeartbeat(worker_id=payload.worker_id, details=payload.details)
        db.add(row)
    else:
        previous_job_id = (row.details or {}).get("active_job_id")
        if previous_job_id and not payload.details.get("active_job_id"):
            interrupted = db.get(Deployment, int(previous_job_id))
            if interrupted and interrupted.status not in {"SUCCEEDED", "FAILED", "CANCELLED"}:
                details = dict(interrupted.details or {})
                details.pop("worker_payload", None)
                details["failure_reason"] = "Worker restarted while this deployment was active; retry the deployment."
                details["completed_at"] = datetime.now(timezone.utc).isoformat()
                interrupted.details = details
                interrupted.status = "FAILED"
                if interrupted.deployment_type == "remote_staging":
                    from app.services.release_approvals import finish_staging_tracking
                    finish_staging_tracking(db, interrupted, success=False, failure_reason=details["failure_reason"])
                project = db.get(Project, interrupted.project_id)
                if project and interrupted.deployment_type == "remote_staging":
                    project.status = "staging_failed"
                if interrupted.deployment_type == "remote_production":
                    _fail_remote_production(db, interrupted, details["failure_reason"])
                elif interrupted.deployment_type == "remote_analysis":
                    if project:
                        project.status = "failed"
                    upsert_step(db, interrupted.project_id, "Repository Analysis", "failed", error=details["failure_reason"])
                elif interrupted.deployment_type == "remote_sync":
                    if project and project.status == "syncing":
                        project.status = details.get("previous_project_status") or "ready"
                if interrupted.deployment_type in {"remote_staging", "remote_cleanup", "remote_production"}:
                    monitoring_service.process_deployment_outcome(db, interrupted)
                if interrupted.deployment_type in {"remote_staging", "remote_cleanup"}:
                    step_name = "Cleanup" if interrupted.deployment_type == "remote_cleanup" else "Staging"
                    upsert_step(db, interrupted.project_id, step_name, "failed", error=details["failure_reason"])
        row.last_seen = datetime.now(timezone.utc)
        row.details = payload.details
    monitoring_service.ingest_kubernetes_snapshot(db, (payload.details or {}).get("kubernetes_monitoring"))
    db.commit()
    return {"ok": True, "last_seen": row.last_seen}


@router.post("/monitoring/events", dependencies=[Depends(_authenticate)])
def ingest_remote_file_activity(payload: RemoteFileActivity, db: Session = Depends(get_db)):
    recorded = monitoring_service.ingest_remote_file_event(
        db, project_id=payload.project_id, relative_path=payload.relative_path,
        event_type=payload.event_type, occurred_at=payload.occurred_at,
    )
    db.commit()
    return {"ok": True, "recorded": recorded}


@router.post("/jobs/claim", dependencies=[Depends(_authenticate)])
def claim_job(db: Session = Depends(get_db)):
    heartbeat_row = db.get(WorkerHeartbeat, settings.worker_id)
    _fail_stale_worker_job(db, heartbeat_row)
    active_count = db.scalar(
        select(func.count(Deployment.id)).where(
            Deployment.deployment_type.in_(["remote_staging", "remote_cleanup", "remote_autoscaling", "remote_production", "remote_analysis", "remote_ai", "remote_sync"]),
            Deployment.status.in_(["RUNNING", "BUILDING", "DEPLOYING", "VERIFYING"]),
        )
    ) or 0
    if active_count >= settings.deployment_max_concurrent_jobs:
        db.commit()
        return {"job": None}
    row = db.scalar(
        select(Deployment)
        .where(Deployment.deployment_type.in_(["remote_staging", "remote_cleanup", "remote_autoscaling", "remote_production", "remote_analysis", "remote_ai", "remote_sync"]), Deployment.status == "QUEUED")
        .order_by(Deployment.created_at.asc(), Deployment.id.asc())
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if row is None:
        db.commit()
        return {"job": None}
    details = dict(row.details or {})
    payload = details.get("worker_payload")
    if not isinstance(payload, dict):
        row.status = "FAILED"
        details.update({"failure_reason": "Queued deployment payload is missing", "completed_at": datetime.now(timezone.utc).isoformat()})
        row.details = details
        db.commit()
        return {"job": None}
    if row.deployment_type == "remote_cleanup":
        source_id = payload.get("source_deployment_id")
        source = db.get(Deployment, source_id) if isinstance(source_id, int) else None
        namespace = payload.get("namespace")
        if (
            payload.get("operation") != "cleanup"
            or payload.get("project_id") != row.project_id
            or source is None
            or source.project_id != row.project_id
            or source.deployment_type != "remote_staging"
            or (source.details or {}).get("namespace") != namespace
            or not isinstance(namespace, str)
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", namespace)
        ):
            row.status = "FAILED"
            details.pop("worker_payload", None)
            details.update({"failure_reason": "Cleanup job failed source deployment validation", "completed_at": datetime.now(timezone.utc).isoformat()})
            row.details = details
            db.commit()
            return {"job": None}
    if row.deployment_type == "remote_autoscaling":
        source_id = payload.get("source_deployment_id")
        source = db.get(Deployment, source_id) if isinstance(source_id, int) else None
        source_details = (source.details or {}) if source else {}
        expected_app = source_details.get("app_name") if isinstance(source_details, dict) else None
        expected_name = f"{expected_app}-green" if source and source.deployment_type == "production_green" else f"{expected_app}-staging"
        valid_config = None
        try:
            from app.services.kubernetes import validate_autoscaling_config
            valid_config = validate_autoscaling_config(payload.get("config") or {})
        except (ValueError, TypeError):
            pass
        if (payload.get("operation") not in {"configure_autoscaling", "remove_autoscaling"}
            or payload.get("project_id") != row.project_id or source is None
            or source.project_id != row.project_id or source.deployment_type not in {"remote_staging", "production_green"}
            or source.status not in {"SUCCEEDED", "healthy", "staging_healthy", "production_healthy", "awaiting_approval"}
            or source_details.get("namespace") != payload.get("namespace")
            or not expected_app or payload.get("deployment_name") != expected_name
            or not isinstance(payload.get("namespace"), str)
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", payload.get("namespace", ""))
            or (payload.get("operation") == "configure_autoscaling" and valid_config != payload.get("config"))):
            row.status = "FAILED"
            details.pop("worker_payload", None)
            details.update({"failure_reason": "Autoscaling job failed source deployment or configuration validation", "completed_at": datetime.now(timezone.utc).isoformat()})
            row.details = details
            db.commit()
            return {"job": None}
    if row.deployment_type == "remote_production":
        payload = dict(payload)
        approval_id = payload.get("approval_id")
        staging_id = payload.get("source_staging_deployment_id")
        approval = db.get(ReleaseApproval, approval_id) if type(approval_id) is int else None
        staging = db.get(Deployment, staging_id) if type(staging_id) is int else None
        project = db.get(Project, row.project_id)
        valid = bool(
            payload.get("operation") == "production"
            and payload.get("project_id") == row.project_id
            and (details.get("approval_id") == approval_id)
            and (details.get("source_staging_deployment_id") == staging_id)
            and approval and approval.project_id == row.project_id
            and approval.status == "Production Deploying" and approval.decision == "approved"
            and approval.staging_deployment_id == staging_id
            and staging and staging.project_id == row.project_id
            and staging.deployment_type == "remote_staging"
            and project and project.repository_url and project.repository_name
        )
        verified, reason, _ = (False, "Approved staging deployment is unavailable", {})
        if valid and staging:
            from app.services.release_approvals import staging_verification
            verified, reason, _ = staging_verification(db, staging)
        if not valid or not verified:
            failure = reason if valid else "Production worker job failed approval, project, or staging validation"
            row.status = "FAILED"
            details.pop("worker_payload", None)
            details.update({"failure_reason": failure, "completed_at": datetime.now(timezone.utc).isoformat()})
            row.details = details
            _fail_remote_production(db, row, failure)
            db.commit()
            return {"job": None}
        analysis = db.query(Analysis).filter(Analysis.project_id == row.project_id).first()
        files = {item.filename: item.content for item in db.query(GeneratedFile).filter(GeneratedFile.project_id == row.project_id).all()}
        if analysis is None or not files.get("Dockerfile") or not any(name.lower().endswith((".yaml", ".yml")) for name in files):
            failure = "Production job is missing the persisted analysis or generated deployment files"
            row.status = "FAILED"
            details.pop("worker_payload", None)
            details.update({"failure_reason": failure, "completed_at": datetime.now(timezone.utc).isoformat()})
            row.details = details
            _fail_remote_production(db, row, failure)
            db.commit()
            return {"job": None}
        staging_details = staging.details if isinstance(staging.details, dict) else {}
        staging_result = staging_details.get("result") if isinstance(staging_details.get("result"), dict) else {}
        staging_image = staging_details.get("image") or staging_result.get("image")
        staging_commit_id = staging_result.get("commit_id")
        from app.agents.kubernetes_agent import sanitize_name
        expected_prefix = f"deploymind/{sanitize_name(project.repository_name)}:"
        if (not isinstance(staging_image, str) or not staging_image.startswith(expected_prefix)
                or not re.fullmatch(r"deploymind/[a-z0-9][a-z0-9._-]*:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", staging_image)
                or not isinstance(staging_commit_id, str) or not staging_commit_id
                or approval.commit_id != staging_commit_id
                or details.get("staging_image") != staging_image
                or details.get("staging_commit_id") != staging_commit_id):
            failure = "Verified staging image is missing or does not match this application; production will not rebuild a different artifact"
            row.status = "FAILED"
            details.pop("worker_payload", None)
            details.update({"failure_reason": failure, "completed_at": datetime.now(timezone.utc).isoformat()})
            row.details = details
            _fail_remote_production(db, row, failure)
            db.commit()
            return {"job": None}
        payload.update({
            "repository_url": project.repository_url,
            "repository_name": project.repository_name,
            "analysis": dict(analysis.analysis_result or {}),
            "dockerfile": files["Dockerfile"],
            "k8s_files": {name: content for name, content in files.items() if name.lower().endswith((".yaml", ".yml"))},
            "namespace": settings.k8s_namespace,
            "staging_image": staging_image,
            "staging_commit_id": staging_commit_id,
        })
    if row.deployment_type == "remote_analysis":
        payload = dict(payload)
        project = db.get(Project, row.project_id)
        if (payload.get("operation") != "analysis" or payload.get("project_id") != row.project_id
                or project is None or project.status != "analyzing"):
            failure = "Repository analysis job failed project or operation validation"
            row.status = "FAILED"
            details.pop("worker_payload", None)
            details.update({"failure_reason": failure, "completed_at": datetime.now(timezone.utc).isoformat()})
            row.details = details
            if project:
                project.status = "failed"
            upsert_step(db, row.project_id, "Repository Analysis", "failed", error=failure)
            db.commit()
            return {"job": None}
        payload["repository_url"] = project.repository_url
        payload["repository_name"] = project.repository_name
    if row.deployment_type == "remote_ai":
        payload = dict(payload)
        project = db.get(Project, row.project_id)
        analysis = db.query(Analysis).filter(Analysis.project_id == row.project_id).first()
        question = payload.get("question")
        conversation = payload.get("conversation", [])
        if (payload.get("operation") != "repository_question" or payload.get("project_id") != row.project_id
                or project is None or analysis is None or not isinstance(question, str)
                or not question.strip() or len(question) > 2000 or not isinstance(conversation, list) or len(conversation) > 8):
            failure = "Repository AI job failed project, analysis, or question validation"
            row.status = "FAILED"
            details.pop("worker_payload", None)
            details.update({"failure_reason": failure, "completed_at": datetime.now(timezone.utc).isoformat()})
            row.details = details
            db.commit()
            return {"job": None}
        ai_context = dict(analysis.analysis_result or {})
        ai_context["repository_url"] = project.repository_url
        payload["analysis"] = ai_context
        payload["repository_url"] = project.repository_url
        payload["repository_name"] = project.repository_name
        payload["conversation"] = conversation[-6:]
    if row.deployment_type == "remote_sync":
        payload = dict(payload)
        project = db.get(Project, row.project_id)
        if (payload.get("operation") != "sync_repository" or payload.get("project_id") != row.project_id
                or project is None or project.status != "syncing"):
            failure = "Repository sync job failed project or operation validation"
            row.status = "FAILED"
            details.pop("worker_payload", None)
            details.update({"failure_reason": failure, "completed_at": datetime.now(timezone.utc).isoformat()})
            row.details = details
            if project and project.status == "syncing":
                project.status = details.get("previous_project_status") or "ready"
            db.commit()
            return {"job": None}
        payload["repository_url"] = project.repository_url
    row.status = "RUNNING"
    details["started_at"] = datetime.now(timezone.utc).isoformat()
    details.setdefault("logs", []).append({"time": details["started_at"], "message": "Claimed by remote worker"})
    row.details = details
    if row.deployment_type == "remote_production":
        approval_id = details.get("approval_id")
        create_notification(db, event_key=f"production:{row.id}:started", notification_type="production_started",
                            title="Production deployment started",
                            message="The EC2 worker has started the approved production rollout.",
                            project_id=row.project_id, deployment_id=row.id,
                            approval_id=approval_id if isinstance(approval_id, int) else None)
    heartbeat_details = dict(heartbeat_row.details or {}) if heartbeat_row else {}
    heartbeat_details["active_job_id"] = row.id
    if heartbeat_row:
        heartbeat_row.details = heartbeat_details
    else:
        # A claim can race the first heartbeat after service startup. Persist
        # the active job here so a worker crash is still recoverable.
        db.add(WorkerHeartbeat(worker_id=settings.worker_id, details=heartbeat_details))
    project = db.get(Project, row.project_id)
    if project and row.deployment_type not in {"remote_autoscaling", "remote_production", "remote_analysis", "remote_ai", "remote_sync"}:
        project.status = "deploying"
    db.commit()
    return {"job": {"id": row.id, **payload}}


@router.post("/jobs/{job_id}/workspace-update", dependencies=[Depends(_authenticate)])
def workspace_update(job_id: int, update: WorkspaceUpdate, db: Session = Depends(get_db)):
    row = db.get(Deployment, job_id)
    heartbeat = db.get(WorkerHeartbeat, settings.worker_id)
    if (row is None or row.deployment_type != "remote_analysis"
            or row.status not in {"RUNNING", "BUILDING", "DEPLOYING", "VERIFYING"}
            or row.project_id != update.project_id
            or (heartbeat.details or {}).get("active_job_id") != row.id):
        raise HTTPException(status_code=409, detail="Workspace update does not match the active authenticated analysis job")
    project = db.get(Project, row.project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Analysis project no longer exists")
    if update.operation == "project_status":
        if update.status not in {"analyzing", "ready", "failed"}:
            raise HTTPException(status_code=422, detail="Unsupported analysis project status")
        project.status = update.status
    elif update.operation == "pipeline_step":
        allowed_names = {"Repository Analysis", "Repository Intelligence", "Security", "Docker", "Kubernetes", "Tests"}
        if update.name not in allowed_names or update.status not in {"queued", "running", "completed", "failed", "warning", "skipped"}:
            raise HTTPException(status_code=422, detail="Unsupported analysis pipeline update")
        upsert_step(db, project.id, update.name, update.status, result=_redact(update.result or "") or None,
                    error=_redact(update.error or "") or None)
    elif update.operation == "analysis":
        if not isinstance(update.analysis, dict):
            raise HTTPException(status_code=422, detail="Analysis result is missing")
        analysis = db.query(Analysis).filter(Analysis.project_id == project.id).first()
        if analysis is None:
            analysis = Analysis(project_id=project.id)
            db.add(analysis)
        analysis.language = update.analysis.get("language")
        analysis.framework = update.analysis.get("framework")
        analysis.package_manager = update.analysis.get("package_manager")
        analysis.entrypoint = update.analysis.get("entrypoint")
        analysis.test_command = update.analysis.get("test_command")
        analysis.has_dockerfile = bool(update.analysis.get("has_dockerfile"))
        if update.security_score is not None:
            analysis.security_score = update.security_score
        analysis.analysis_result = update.analysis
    elif update.operation == "generated_files":
        from pathlib import PurePosixPath
        files = update.files
        if not isinstance(files, dict) or len(files) > 100:
            raise HTTPException(status_code=422, detail="Generated file payload is invalid")
        size = 0
        for name, content in files.items():
            path = PurePosixPath(name)
            if not name or "\\" in name or path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
                raise HTTPException(status_code=422, detail="Generated file path is invalid")
            if not isinstance(content, str):
                raise HTTPException(status_code=422, detail="Generated file content must be text")
            size += len(content.encode("utf-8"))
        if size > 8 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Generated files exceed the 8 MiB worker update limit")
        db.query(GeneratedFile).filter(GeneratedFile.project_id == project.id).delete()
        db.add_all([GeneratedFile(project_id=project.id, filename=name, content=content) for name, content in files.items()])
    else:
        raise HTTPException(status_code=422, detail="Unsupported workspace update operation")
    details = dict(row.details or {})
    logs = list(details.get("logs") or [])[-499:]
    if update.operation == "pipeline_step":
        message = f"{update.name}: {update.status}"
        if update.result:
            message += f" · {update.result[:300]}"
        if update.error:
            message += f" · {update.error[:300]}"
    else:
        message = {"project_status": f"Repository analysis {update.status}",
                   "analysis": "Repository analysis results saved",
                   "generated_files": f"Saved {len(update.files or {})} generated deployment file(s)"}.get(update.operation, "Worker update recorded")
    logs.append({"time": datetime.now(timezone.utc).isoformat(), "message": _redact(message)})
    details["logs"] = logs
    row.details = details
    db.commit()
    return {"ok": True}


@router.post("/jobs/{job_id}/progress", dependencies=[Depends(_authenticate)])
def update_progress(job_id: int, update: ProgressUpdate, db: Session = Depends(get_db)):
    row = db.get(Deployment, job_id)
    supported = {"remote_staging", "remote_cleanup", "remote_autoscaling", "remote_production", "remote_analysis", "remote_ai", "remote_sync"}
    if row is None or row.deployment_type not in supported:
        raise HTTPException(status_code=404, detail="Deployment job not found")
    if row.status in {"SUCCEEDED", "FAILED", "CANCELLED"}:
        return {"ok": True, "terminal": True}
    details = dict(row.details or {})
    details["logs"] = (details.get("logs") or [])[-499:]
    details["logs"].append({"time": datetime.now(timezone.utc).isoformat(), "message": _redact(update.message)})
    details["phase"] = update.status
    row.status = update.status
    row.details = details
    if row.deployment_type == "remote_production":
        upsert_step(db, row.project_id, "Production", "running", result=_redact(update.message))
    elif row.deployment_type in {"remote_staging", "remote_cleanup"}:
        upsert_step(db, row.project_id, "Staging", "running", result=_redact(update.message))
    db.commit()
    return {"ok": True}


@router.post("/jobs/{job_id}/complete", dependencies=[Depends(_authenticate)])
def complete_job(job_id: int, update: Completion, db: Session = Depends(get_db)):
    row = db.get(Deployment, job_id)
    supported = {"remote_staging", "remote_cleanup", "remote_autoscaling", "remote_production", "remote_analysis", "remote_ai", "remote_sync"}
    if row is None or row.deployment_type not in supported:
        raise HTTPException(status_code=404, detail="Deployment job not found")
    if row.status in {"SUCCEEDED", "FAILED", "CANCELLED"}:
        return {"ok": True, "terminal": True}
    details = dict(row.details or {})
    if row.deployment_type == "remote_production":
        return _complete_remote_production(db, row, update, details)
    if row.deployment_type == "remote_sync":
        details.pop("worker_payload", None)
        details["result"] = update.result
        details["failure_reason"] = _redact(update.failure_reason or "") if update.failure_reason else None
        details["completed_at"] = datetime.now(timezone.utc).isoformat()
        row.status = update.status
        row.details = details
        project = db.get(Project, row.project_id)
        if project:
            if update.status == "SUCCEEDED":
                try:
                    from app.services.repository_sync import apply_repository_sync
                    sync_result = apply_repository_sync(
                        db, project, update.result.get("snapshot") or {},
                        previous_project_status=details.get("previous_project_status"),
                    )
                    details["result"] = {**update.result, **sync_result}
                    row.details = details
                except (TypeError, ValueError) as exc:
                    row.status = "FAILED"
                    details["failure_reason"] = str(exc)
                    project.status = details.get("previous_project_status") or "ready"
            elif project.status == "syncing":
                project.status = details.get("previous_project_status") or "ready"
        heartbeat = db.get(WorkerHeartbeat, settings.worker_id)
        if heartbeat and (heartbeat.details or {}).get("active_job_id") == row.id:
            heartbeat_details = dict(heartbeat.details or {})
            heartbeat_details.pop("active_job_id", None)
            heartbeat.details = heartbeat_details
        db.commit()
        return {"ok": True}
    if row.deployment_type in {"remote_analysis", "remote_ai"}:
        details.pop("worker_payload", None)
        details["result"] = update.result
        details["failure_reason"] = _redact(update.failure_reason or "") if update.failure_reason else None
        details["completed_at"] = datetime.now(timezone.utc).isoformat()
        row.status = update.status
        row.details = details
        if row.deployment_type == "remote_analysis" and update.status == "FAILED":
            project = db.get(Project, row.project_id)
            if project:
                project.status = "failed"
            upsert_step(db, row.project_id, "Repository Analysis", "failed", error=details["failure_reason"] or "EC2 analysis failed")
        heartbeat = db.get(WorkerHeartbeat, settings.worker_id)
        if heartbeat and (heartbeat.details or {}).get("active_job_id") == row.id:
            heartbeat_details = dict(heartbeat.details or {})
            heartbeat_details.pop("active_job_id", None)
            heartbeat.details = heartbeat_details
        db.commit()
        return {"ok": True}
    details.pop("worker_payload", None)
    details["result"] = update.result
    details["image"] = update.result.get("image")
    details["namespace"] = update.result.get("namespace", details.get("namespace"))
    details["app_name"] = update.result.get("app_name")
    details["application_port"] = update.result.get("application_port")
    details["ingress_hostname"] = (update.result.get("smoke") or {}).get("url")
    details["smoke_test"] = update.result.get("smoke")
    details["smoke"] = update.result.get("smoke")
    details["failure_reason"] = _redact(update.failure_reason or "", max_length=4000) if update.failure_reason else None
    if update.status == "FAILED":
        details["failure_analysis"] = explain_deployment_failure(details["failure_reason"], details.get("logs"))
    details["completed_at"] = datetime.now(timezone.utc).isoformat()
    row.status = update.status
    row.details = details
    if row.deployment_type == "remote_staging":
        from app.services.release_approvals import finish_staging_tracking
        finish_staging_tracking(db, row, success=update.status == "SUCCEEDED",
                                failure_reason=details.get("failure_reason"))
        if update.status == "FAILED":
            create_notification(db, event_key=f"deployment:{row.id}:failed", notification_type="deployment_failed",
                                title="Staging deployment failed",
                                message=(details.get("failure_reason") or "The EC2 worker reported a staging failure.")[:1900],
                                severity="critical", project_id=row.project_id, deployment_id=row.id)
    monitoring_service.process_deployment_outcome(db, row)
    heartbeat_row = db.get(WorkerHeartbeat, settings.worker_id)
    if heartbeat_row and (heartbeat_row.details or {}).get("active_job_id") == row.id:
        heartbeat_details = dict(heartbeat_row.details or {})
        heartbeat_details.pop("active_job_id", None)
        heartbeat_row.details = heartbeat_details
    project = db.get(Project, row.project_id)
    if row.deployment_type == "remote_autoscaling":
        source_id = (details.get("source_deployment_id") or (details.get("worker_payload") or {}).get("source_deployment_id"))
        source_id = source_id or (row.details or {}).get("source_deployment_id")
        if source_id:
            source = db.get(Deployment, int(source_id))
            if source and source.project_id == row.project_id:
                source_details = dict(source.details or {})
                if update.status == "SUCCEEDED":
                    source_details["autoscaling"] = update.result
                    if update.result.get("operation") in {"removed", "already-absent"}:
                        source_details.pop("autoscaling", None)
                source_details["autoscaling_operation"] = {"job_id": row.id, "status": update.status, "completed_at": details["completed_at"],
                                                            "message": update.result.get("message") or details["failure_reason"]}
                source.details = source_details
    if project:
        if row.deployment_type == "remote_autoscaling":
            pass
        elif row.deployment_type == "remote_cleanup":
            if update.status == "SUCCEEDED":
                source_id = update.result.get("source_deployment_id")
                source = db.get(Deployment, int(source_id)) if source_id else None
                if source and source.project_id == row.project_id:
                    source.status = "CLEANED_UP"
                    source_details = dict(source.details or {})
                    source_details["cleaned_up_at"] = details["completed_at"]
                    source.details = source_details
            other_success = db.query(Deployment).filter(
                Deployment.project_id == row.project_id,
                Deployment.deployment_type == "remote_staging",
                Deployment.status == "SUCCEEDED",
            ).count()
            project.status = "staging_healthy" if other_success else "ready"
        elif row.deployment_type == "remote_staging":
            # A delayed completion from an earlier attempt must not overwrite
            # the state of the newer staged/approved release shown to users.
            latest_staging = db.query(Deployment).filter(
                Deployment.project_id == row.project_id,
                Deployment.deployment_type == "remote_staging",
            ).order_by(Deployment.created_at.desc(), Deployment.id.desc()).first()
            release_state = project.status in {"release_awaiting_approval", "release_approved", "production_deploying", "production_healthy"}
            if latest_staging and latest_staging.id == row.id and not release_state:
                project.status = "staging_healthy" if update.status == "SUCCEEDED" else "staging_failed"
    if row.deployment_type != "remote_autoscaling":
        upsert_step(
            db,
            row.project_id,
            "Staging",
            "completed" if update.status == "SUCCEEDED" else "failed",
            result=(update.result.get("message") or "Remote deployment succeeded") if update.status == "SUCCEEDED" else None,
            error=details["failure_reason"] if update.status == "FAILED" else None,
        )
    db.commit()
    return {"ok": True}
