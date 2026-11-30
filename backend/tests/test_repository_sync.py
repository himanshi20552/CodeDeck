from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import deployments
from app.core.config import settings
from app.db.database import Base
from app.db.models import Analysis, PipelineStep, Project
from app.services.repository_sync import apply_repository_sync


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=engine)
Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _snapshot(commit_id: str) -> dict:
    return {
        "branch": "main", "commit_id": commit_id, "commit_message": "Sync test",
        "files": ["src/app.js"], "file_count": 1, "comparison_available": True,
        "added": [], "modified": ["src/app.js"], "deleted": [],
        "change_summary": "Compared this commit with its parent: 0 added, 1 modified, 0 deleted file(s).",
    }


def _project_with_analysis(db):
    project = Project(repository_url="https://github.com/acme/demo", repository_name="demo", status="ready")
    db.add(project)
    db.flush()
    db.add(Analysis(project_id=project.id, analysis_result={"repository_snapshot": _snapshot("old-commit")}))
    db.add(PipelineStep(project_id=project.id, name="Repository Analysis", status="completed", result="Previous analysis"))
    db.commit()
    return project


def test_new_sync_requires_analysis_before_staging_and_preserves_generated_record_context():
    db = Session()
    project = _project_with_analysis(db)
    result = apply_repository_sync(db, project, _snapshot("new-commit"), previous_project_status="ready")
    db.commit()

    analysis = db.query(Analysis).filter_by(project_id=project.id).one()
    step = db.query(PipelineStep).filter_by(project_id=project.id, name="Repository Analysis").one()
    assert result["changed"] is True
    assert project.status == "repository_updated"
    assert analysis.analysis_result["requires_reanalysis"] is True
    assert analysis.analysis_result["latest_remote_snapshot"]["commit_id"] == "new-commit"
    assert step.status == "pending"

    response = deployments.deploy_staging(project.id, background_tasks=None, db=db)
    assert response.status_code == 409
    assert b"Run fresh analysis" in response.body
    db.close()


def test_same_commit_sync_restores_prior_status_without_requiring_analysis():
    db = Session()
    project = _project_with_analysis(db)
    project.status = "syncing"
    result = apply_repository_sync(db, project, _snapshot("old-commit"), previous_project_status="staging_healthy")
    db.commit()

    analysis = db.query(Analysis).filter_by(project_id=project.id).one()
    assert result["changed"] is False
    assert project.status == "staging_healthy"
    assert analysis.analysis_result["requires_reanalysis"] is False
    db.close()
