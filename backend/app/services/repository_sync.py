"""Persist the result of a deliberately requested repository sync.

The sync operation only observes the remote Git snapshot.  It never changes a
developer's repository or stages/deploys a commit by itself.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.db.models import Analysis, PipelineStep, Project


def apply_repository_sync(
    db: Session,
    project: Project,
    snapshot: dict,
    *,
    previous_project_status: str | None = None,
) -> dict:
    """Record a fetched Git snapshot and require analysis when it changed."""
    commit_id = snapshot.get("commit_id")
    if not isinstance(commit_id, str) or not commit_id:
        raise ValueError("Repository sync did not return a commit identifier")

    analysis = db.query(Analysis).filter(Analysis.project_id == project.id).first()
    payload = dict(analysis.analysis_result or {}) if analysis else {}
    analyzed_snapshot = payload.get("repository_snapshot")
    analyzed_commit = analyzed_snapshot.get("commit_id") if isinstance(analyzed_snapshot, dict) else None
    changed = analyzed_commit != commit_id
    now = datetime.now(timezone.utc).isoformat()
    payload["latest_remote_snapshot"] = snapshot
    payload["repository_sync"] = {
        "status": "reanalysis_required" if changed else "up_to_date",
        "synced_at": now,
        "commit_id": commit_id,
        "previous_analyzed_commit_id": analyzed_commit,
    }

    if analysis is not None:
        payload["requires_reanalysis"] = changed
        analysis.analysis_result = payload

    if changed:
        project.status = "repository_updated"
        message = "A newer commit was found. Run fresh analysis before staging this revision."
        for step in db.query(PipelineStep).filter(PipelineStep.project_id == project.id).all():
            step.status = "pending"
            step.result = message
            step.error = None
            step.started_at = None
            step.completed_at = None
    elif project.status == "syncing":
        project.status = previous_project_status or "ready"

    return {"changed": changed, "snapshot": snapshot, "message": (
        "New commit detected. Fresh analysis is required before staging." if changed
        else "Already up to date with the analyzed commit."
    )}
