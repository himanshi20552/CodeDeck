"""Poll the CodeDeck control plane and execute bounded staging jobs on EC2."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import queue
import random
import re
import shutil
import subprocess
import threading
import time
from threading import Lock

import httpx
try:
    from watchdog.events import FileSystemEventHandler
except ImportError:
    class FileSystemEventHandler:  # type: ignore[no-redef]
        pass

from app.core.config import settings
from app.core.deployment_context import use_deployment_target

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [worker] %(message)s")
logger = logging.getLogger("codedeck.worker")


_WORKSPACE_EXCLUDED = {".git", "node_modules", "venv", ".venv", "env", "__pycache__", "pycache", "build", "dist", ".docker", ".cache", "target", "vendor"}
_SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".crt"}


class WorkspaceWatchdog:
    """Forward safe filesystem metadata from EC2 repository workspaces.

    This uses explicit non-recursive watches per permitted directory so the
    observer never recurses through `.git`, dependencies or virtualenvs.
    """
    def __init__(self, client: "WorkerClient") -> None:
        self.client = client
        self.root = Path(settings.workspace_dir).resolve()
        self._observer = None
        self._watches: set[str] = set()
        self._queue: queue.Queue[dict] = queue.Queue(maxsize=10000)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_error: str | None = None
        self.last_event_at: str | None = None

    @staticmethod
    def _excluded(relative: Path) -> bool:
        parts = [part.lower() for part in relative.parts]
        return (any(part in _WORKSPACE_EXCLUDED or part in {".aws", ".ssh", ".kube"} for part in parts)
                or any(part == ".env" or part.startswith(".env.") or "secret" in part or "credential" in part for part in parts)
                or relative.suffix.lower() in _SENSITIVE_SUFFIXES)

    def _identify(self, raw_path: str) -> tuple[int, str] | None:
        try:
            candidate = Path(raw_path).resolve(strict=False)
            relative = candidate.relative_to(self.root)
        except (OSError, RuntimeError, ValueError):
            return None
        if not relative.parts or not re.fullmatch(r"project_(\d+)", relative.parts[0]):
            return None
        if self._excluded(relative):
            return None
        return int(relative.parts[0].split("_", 1)[1]), Path(*relative.parts[1:]).as_posix()

    def _schedule_tree(self, base: Path) -> None:
        if not self._observer:
            return
        try:
            base = base.resolve(strict=False)
            project = self._identify(str(base))
            if not project or not base.is_dir():
                return
        except OSError:
            return
        for current, directories, _ in os.walk(base, followlinks=False):
            current_path = Path(current)
            try:
                directories[:] = [name for name in directories if not (current_path / name).is_symlink() and not self._excluded((current_path / name).relative_to(self.root))]
            except ValueError:
                return
            key = str(current_path)
            if key not in self._watches:
                self._observer.schedule(_WorkspaceHandler(self), key, recursive=False)
                self._watches.add(key)

    def start(self) -> None:
        try:
            from watchdog.observers import Observer
        except ImportError:
            self.last_error = "Python Watchdog is not installed on the EC2 worker"
            return
        if not self.root.is_dir():
            self.last_error = "EC2 repository workspace root is unavailable"
            return
        try:
            self._observer = Observer()
            self._observer.schedule(_WorkspaceHandler(self), str(self.root), recursive=False)
            self._watches.add(str(self.root))
            for path in self.root.iterdir():
                if path.is_dir() and re.fullmatch(r"project_\d+", path.name):
                    self._schedule_tree(path)
            self._observer.start()
            self._thread = threading.Thread(target=self._drain, name="codedeck-worker-watchdog", daemon=True)
            self._thread.start()
        except Exception as exc:
            self.last_error = f"EC2 Watchdog could not start ({type(exc).__name__})"

    def status(self) -> dict:
        return {"status": "available" if self._observer and self._observer.is_alive() else "unavailable",
                "observer_running": bool(self._observer and self._observer.is_alive()),
                "workspace_root": str(self.root), "last_event_at": self.last_event_at, "last_error": self.last_error}

    def handle(self, event_type: str, source: str, destination: str | None = None, is_directory: bool = False) -> None:
        if is_directory:
            if event_type in {"created", "moved"}:
                self._schedule_tree(Path(destination or source))
            return
        identified = self._identify(destination if event_type == "moved" and destination else source)
        if not identified or not identified[1]:
            return
        project_id, relative = identified
        normalized = "moved" if event_type == "moved" else event_type
        try:
            self._queue.put_nowait({"project_id": project_id, "relative_path": relative, "event_type": normalized,
                                    "occurred_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        except queue.Full:
            self.last_error = "EC2 Watchdog event queue is full"

    def _drain(self) -> None:
        pending: dict[tuple[int, str, str], dict] = {}
        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=0.25)
                key = (item["project_id"], item["relative_path"], item["event_type"])
                item["received_at"] = time.monotonic()
                pending[key] = item
            except queue.Empty:
                pass
            now = time.monotonic()
            for key, item in list(pending.items()):
                if item["event_type"] != "modified" or now - item["received_at"] >= 0.75:
                    pending.pop(key, None)
                    try:
                        self.client.post("/api/worker/monitoring/events", item)
                        self.last_event_at = item["occurred_at"]
                    except Exception as exc:
                        self.last_error = f"Could not forward workspace activity ({type(exc).__name__})"


class _WorkspaceHandler(FileSystemEventHandler):
    def __init__(self, watcher: WorkspaceWatchdog) -> None:
        self.watcher = watcher

    def on_created(self, event): self.watcher.handle("created", event.src_path, is_directory=event.is_directory)
    def on_modified(self, event):
        if not event.is_directory: self.watcher.handle("modified", event.src_path)
    def on_deleted(self, event): self.watcher.handle("deleted", event.src_path, is_directory=event.is_directory)
    def on_moved(self, event): self.watcher.handle("moved", event.src_path, event.dest_path, event.is_directory)


class WorkerClient:
    def __init__(self) -> None:
        self.base_url = settings.remote_worker_url.rstrip("/")
        self.client = httpx.Client(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {settings.remote_worker_token}"},
            timeout=httpx.Timeout(20.0),
        )
        self._state_lock = Lock()
        self.active_job_id: int | None = None
        self.workspace_watchdog: WorkspaceWatchdog | None = None
        from app.services.kubernetes_monitor import CachedClusterSampler
        self.kubernetes_sampler = CachedClusterSampler()

    def post(self, path: str, payload: dict) -> dict:
        for attempt in range(5):
            try:
                response = self.client.post(path, json=payload)
                if response.status_code < 500 and response.status_code != 429:
                    response.raise_for_status()
                    return response.json()
                if attempt == 4:
                    response.raise_for_status()
                request_id = response.headers.get("x-request-id") or response.headers.get("x-correlation-id")
                logger.warning(
                    "control-plane POST %s returned HTTP %s (request_id=%s); retry %s/4",
                    path, response.status_code, request_id or "unavailable", attempt + 1,
                )
            except httpx.HTTPStatusError:
                raise
            except httpx.TransportError as exc:
                if attempt == 4:
                    raise
                logger.warning(
                    "control-plane POST %s transport failure (%s); retry %s/4",
                    path, type(exc).__name__, attempt + 1,
                )
            time.sleep(min(30.0, (2 ** attempt) + random.random()))
        raise RuntimeError("Control-plane request retries exhausted")

    def health_details(self) -> dict:
        disk = shutil.disk_usage(settings.workspace_dir)
        details = {"docker": False, "docker_buildx": False, "k3s": False, "disk_free_bytes": disk.free}
        if self.workspace_watchdog:
            details["workspace_monitoring"] = self.workspace_watchdog.status()
        try:
            details["memory_available_bytes"] = os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        except (AttributeError, OSError, ValueError):
            details["memory_available_bytes"] = None
        try:
            from app.services.docker import _docker_cli, _docker_env

            docker_cli = _docker_cli()
            details["docker_cli"] = docker_cli
            with use_deployment_target("remote"):
                docker_env = _docker_env()
            docker_commands = (
                ([docker_cli, "info"], "docker"),
                ([docker_cli, "buildx", "version"], "docker_buildx"),
            )
            for command, key in docker_commands:
                try:
                    proc = subprocess.run(command, capture_output=True, text=True, timeout=8, env=docker_env)
                    details[key] = proc.returncode == 0
                    if key == "docker_buildx" and proc.returncode == 0:
                        details["docker_buildx_version"] = (proc.stdout or proc.stderr).strip()[:200]
                except Exception:
                    details[key] = False
        except Exception as exc:
            details["docker_cli_error"] = type(exc).__name__
        try:
            snapshot = self.kubernetes_sampler.sample()
            details["kubernetes_monitoring"] = snapshot
            details["k3s"] = snapshot.get("status") == "available"
            details["node_status"] = ", ".join(
                f"{node['name']}:{'Ready' if node.get('ready') else 'NotReady'}"
                for node in snapshot.get("nodes", [])
            )[:500]
        except Exception as exc:
            details["kubernetes_monitoring"] = {
                "status": "unavailable", "sampled_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "message": f"Kubernetes monitoring failed ({type(exc).__name__})", "alerts": [],
                "deployments": [], "pods": [], "hpas": [],
                "metrics": {"status": "unavailable", "message": "Kubernetes metrics are unavailable.", "pods": [], "nodes": []},
            }
        return details

    def heartbeat(self) -> None:
        with self._state_lock:
            active_job_id = self.active_job_id
        details = self.health_details()
        details["active_job_id"] = active_job_id
        self.post("/api/worker/heartbeat", {"worker_id": settings.worker_id, "details": details})


def _phase(message: str) -> str:
    text = message.lower()
    if "production" in text or "traffic" in text:
        return "VERIFYING" if "traffic" in text or "smoke" in text or "healthy" in text else "DEPLOYING"
    if "build" in text or "image" in text:
        return "BUILDING"
    if "rollout" in text or "smoke" in text or "healthy" in text or "wait" in text:
        return "VERIFYING"
    if "appl" in text or "service" in text or "namespace" in text:
        return "DEPLOYING"
    return "RUNNING"


def _answer_repository_question_compat(project_id: int, question: str, context: dict, conversation: list[dict]) -> object:
    """Call repository Q&A across staged worker/application versions.

    The control plane can send conversational context as soon as it is
    deployed, while an EC2 worker may still have the earlier three-argument
    answer function.  A follow-up question must still receive a grounded
    answer during that rolling-update window rather than failing the job.
    """
    from app.services.repository_ai import answer_repository_question
    try:
        return answer_repository_question(project_id, question, context, conversation=conversation)
    except TypeError as exc:
        if "unexpected keyword argument 'conversation'" not in str(exc):
            raise
        logger.info("worker repository AI does not yet support conversation context; retrying without it")
        return answer_repository_question(project_id, question, context)


def _execute(client: WorkerClient, job: dict) -> None:
    job_id = int(job["id"])
    with client._state_lock:
        client.active_job_id = job_id
    logger.info("claimed deployment job %s", job_id)
    def report(message: str) -> None:
        try:
            client.post(
                f"/api/worker/jobs/{job_id}/progress",
                {"status": _phase(message), "message": message[:1000]},
            )
        except Exception as exc:
            logger.warning("progress update for job %s failed (%s)", job_id, type(exc).__name__)

    payload = job
    execution_succeeded = False
    partial_result: dict = {}
    try:
        if payload.get("operation") == "sync_repository":
            from app.services.github import cleanup_repository, clone_repository, repository_snapshot_metadata

            project_id = int(payload.get("project_id") or 0)
            repository_url = payload.get("repository_url")
            if project_id <= 0 or not isinstance(repository_url, str):
                raise ValueError("Repository sync job is missing its project or repository URL")
            destination = Path(settings.workspace_dir) / f"project_{project_id}_sync_{job_id}"
            try:
                report("Fetching the latest commit from the registered repository")
                clone_repository(repository_url, destination)
                snapshot = repository_snapshot_metadata(destination)
            finally:
                cleanup_repository(destination)
            execution_succeeded = True
            client.post(f"/api/worker/jobs/{job_id}/complete", {
                "status": "SUCCEEDED", "result": {"snapshot": snapshot},
            })
            return

        if payload.get("operation") == "cleanup":
            from app.services import kubernetes as k8s_svc
            namespace = str(payload.get("namespace") or "")
            if payload.get("project_id") is None or payload.get("source_deployment_id") is None:
                raise ValueError("Cleanup job is missing its project or source deployment")
            report("Removing deployment resources and preserving persistent volumes")
            result = k8s_svc.cleanup_namespace_resources(namespace)
            execution_succeeded = True
            client.post(
                f"/api/worker/jobs/{job_id}/complete",
                {"status": "SUCCEEDED", "result": {**result, "source_deployment_id": payload["source_deployment_id"]}},
            )
            return

        if payload.get("operation") in {"configure_autoscaling", "remove_autoscaling"}:
            from app.services import kubernetes as k8s_svc
            with use_deployment_target("remote"):
                if payload["operation"] == "configure_autoscaling":
                    report("Validating Metrics Server, resource requests, and autoscaling/v2")
                    result = k8s_svc.apply_autoscaler(
                        payload["namespace"], payload["deployment_name"], int(payload["source_deployment_id"]),
                        payload["config"], payload.get("original_replicas"),
                    )
                else:
                    report("Removing the CodeDeck-owned autoscaler and restoring the saved replica count")
                    result = k8s_svc.remove_autoscaler(
                        payload["namespace"], payload["deployment_name"], int(payload["source_deployment_id"]),
                        payload.get("original_replicas"),
                    )
            execution_succeeded = True
            client.post(f"/api/worker/jobs/{job_id}/complete", {"status": "SUCCEEDED", "result": result})
            return

        if payload.get("operation") == "production":
            required = ("project_id", "approval_id", "source_staging_deployment_id", "repository_url", "repository_name")
            if any(payload.get(name) is None for name in required):
                raise ValueError("Approved production job is missing required release data")
            from app.agents.deployment_agent import deploy_green, switch_traffic
            report("Building the approved production GREEN release")
            with use_deployment_target("remote"):
                production = deploy_green(
                    project_id=int(payload["project_id"]),
                    repository_url=payload["repository_url"],
                    repository_name=payload["repository_name"],
                    analysis=payload.get("analysis") or {},
                    dockerfile=payload.get("dockerfile") or "",
                    k8s_files=payload.get("k8s_files") or {},
                    staging_image=payload.get("staging_image"),
                    staging_commit_id=payload.get("staging_commit_id"),
                )
                production_data = production.model_dump(mode="json")
                partial_result["production"] = production_data
                if (production_data.get("smoke") or {}).get("status") not in {"passed", "success", "healthy"}:
                    raise RuntimeError("Production GREEN rollout did not pass its smoke test; traffic was not switched")
                report("Production GREEN is healthy; switching application traffic")
                traffic = switch_traffic(production_data.get("app_name") or payload["repository_name"], production_data.get("namespace"))
                partial_result["traffic_switch"] = traffic
                if traffic.get("status") != "healthy" or (traffic.get("smoke") or {}).get("status") not in {"passed", "success", "healthy"}:
                    raise RuntimeError("Production traffic switch or post-switch smoke verification failed")
            execution_succeeded = True
            client.post(f"/api/worker/jobs/{job_id}/complete", {"status": "SUCCEEDED", "result": partial_result})
            return

        if payload.get("operation") == "analysis":
            from app.graph.workflow import run_analysis_workflow
            report("Starting repository analysis on the EC2 worker")
            def persist(update: dict) -> None:
                client.post(f"/api/worker/jobs/{job_id}/workspace-update", update)
            final = run_analysis_workflow(
                project_id=int(payload["project_id"]), repository_url=payload["repository_url"],
                repository_name=payload["repository_name"], persistence_sink=persist,
            )
            if final.get("status") == "failed":
                errors = final.get("errors") or []
                failure = errors[0].get("message") if errors and isinstance(errors[0], dict) else "Repository analysis failed on the EC2 worker"
                client.post(f"/api/worker/jobs/{job_id}/complete", {
                    "status": "FAILED", "failure_reason": str(failure)[:4000],
                    "result": {"workflow_status": final.get("status")},
                })
            else:
                client.post(f"/api/worker/jobs/{job_id}/complete", {
                    "status": "SUCCEEDED", "result": {"workflow_status": final.get("status")},
                })
            execution_succeeded = True
            return

        if payload.get("operation") == "repository_question":
            report("Indexing repository and preparing a grounded answer on the EC2 worker")
            context = dict(payload.get("analysis") or {})
            context["repository_url"] = payload["repository_url"]
            result = _answer_repository_question_compat(
                int(payload["project_id"]), payload["question"], context, payload.get("conversation") or []
            )
            execution_succeeded = True
            client.post(f"/api/worker/jobs/{job_id}/complete", {
                "status": "SUCCEEDED", "result": result.model_dump(mode="json"),
            })
            return

        from app.agents.deployment_agent import deploy_staging
        with use_deployment_target("remote"):
            result = deploy_staging(
                project_id=int(payload["project_id"]),
                repository_url=payload["repository_url"],
                repository_name=payload["repository_name"],
                analysis=payload.get("analysis") or {},
                dockerfile="",
                k8s_files=payload.get("k8s_files") or {},
                progress=report,
                namespace=payload["namespace"],
                image_tag=f"d{job_id}",
            )
        execution_succeeded = True
        client.post(
            f"/api/worker/jobs/{job_id}/complete",
            {"status": "SUCCEEDED", "result": result.model_dump(mode="json")},
        )
        logger.info("deployment job %s succeeded", job_id)
    except Exception as exc:
        if execution_succeeded:
            logger.exception("job %s executed successfully but its final status could not be confirmed by the backend", job_id)
            return
        message = str(exc).replace(settings.github_token, "[REDACTED]") if settings.github_token else str(exc)
        logger.exception("deployment job %s failed", job_id)
        # Staging uses one namespace per project attempt. Remove partially
        # applied application resources after a failed run while retaining PVCs.
        if payload.get("operation") is None and isinstance(payload.get("namespace"), str):
            try:
                from app.services.kubernetes import cleanup_namespace_resources
                with use_deployment_target("remote"):
                    cleanup = cleanup_namespace_resources(payload["namespace"])
                partial_result["failure_cleanup"] = {"status": "SUCCEEDED", **cleanup}
            except Exception as cleanup_exc:
                logger.warning("failed to clean partial staging namespace for job %s: %s", job_id, type(cleanup_exc).__name__)
                partial_result["failure_cleanup"] = {"status": "FAILED", "error": str(cleanup_exc)[-1000:]}
        try:
            client.post(
                f"/api/worker/jobs/{job_id}/complete",
                {"status": "FAILED", "failure_reason": message[-4000:], "result": partial_result},
            )
        except Exception:
            logger.exception("could not persist failure for job %s", job_id)
    finally:
        with client._state_lock:
            client.active_job_id = None


def main() -> None:
    # kubectl 1.33+ loads optional user preferences from ~/.kube/kuberc by
    # default. The worker runs as a service account and does not use them.
    os.environ["KUBERC"] = "off"
    if not settings.remote_worker_url or not settings.remote_worker_token:
        raise SystemExit("REMOTE_WORKER_URL and REMOTE_WORKER_TOKEN must be configured for the worker")
    client = WorkerClient()
    Path(settings.workspace_dir).mkdir(parents=True, exist_ok=True)
    client.workspace_watchdog = WorkspaceWatchdog(client)
    client.workspace_watchdog.start()
    stop = threading.Event()
    # Establish the heartbeat row before claiming work. The claim endpoint uses
    # it to associate an in-flight deployment with this worker for recovery.
    client.heartbeat()

    def pulse() -> None:
        while not stop.is_set():
            try:
                client.heartbeat()
            except Exception as exc:
                logger.warning("heartbeat failed: %s", type(exc).__name__)
            stop.wait(settings.worker_heartbeat_interval)

    thread = threading.Thread(target=pulse, name="worker-heartbeat", daemon=True)
    thread.start()
    logger.info("worker %s polling %s", settings.worker_id, client.base_url)
    try:
        while True:
            try:
                response = client.post("/api/worker/jobs/claim", {})
                job = response.get("job")
                if job:
                    _execute(client, job)
                else:
                    time.sleep(settings.worker_poll_interval)
            except Exception as exc:
                logger.warning("poll failed: %s", type(exc).__name__)
                time.sleep(settings.worker_poll_interval)
    except KeyboardInterrupt:
        logger.info("stopping worker")
    finally:
        stop.set()
        thread.join(timeout=2)
        client.client.close()


if __name__ == "__main__":
    main()
