import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from collections.abc import Callable

import httpx

from app.core.config import settings
from app.core.deployment_context import deployment_target
from app.services.deployment_control import DeploymentCancelled
from app.services.observability import measured

logger = logging.getLogger("deploymind")


def _run(args: list[str], timeout: int = 180) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    # kubectl 1.33+ otherwise tries to read ~/.kube/kuberc, which is commonly
    # not readable by the container service account and adds misleading errors
    # to every command. CodeDeck does not rely on kuberc preferences.
    # Do not inherit a service-level value that re-enables kuberc or points it
    # at a user-only preferences file. CodeDeck has no kuberc configuration.
    env["KUBERC"] = "off"
    if settings.kubeconfig:
        env["KUBECONFIG"] = settings.kubeconfig
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)


def prepare_kubeconfig() -> str | None:
    """Make kubectl work from inside the backend container against a local kind cluster."""
    if deployment_target() in {"remote", "k3s"}:
        configured = Path(settings.kubeconfig) if settings.kubeconfig else Path("/etc/rancher/k3s/k3s.yaml")
        if not configured.is_file():
            raise RuntimeError(f"Remote Kubernetes kubeconfig not found: {configured}")
        if not os.access(configured, os.R_OK):
            raise RuntimeError(f"Remote Kubernetes kubeconfig is not readable by the worker: {configured}")
        settings.kubeconfig = str(configured)
        os.environ["KUBECONFIG"] = str(configured)
        return str(configured)
    cluster = settings.kind_cluster_name
    out = Path(settings.workspace_dir) / "kubeconfig"
    out.parent.mkdir(parents=True, exist_ok=True)

    # Preferred: join kind network and use internal API URL (works reliably in Docker)
    if shutil.which("kind") and Path("/var/run/docker.sock").exists():
        container = os.environ.get("HOSTNAME", "agent-backend-1")
        connect = subprocess.run(
            ["docker", "network", "connect", "kind", container],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if connect.returncode != 0 and "already exists" not in (connect.stderr or "").lower():
            logger.warning("could not connect to kind network: %s", (connect.stderr or "")[:200])

        internal = subprocess.run(
            ["kind", "get", "kubeconfig", "--internal", "--name", cluster],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if internal.returncode == 0 and internal.stdout.strip():
            out.write_text(internal.stdout, encoding="utf-8")
            os.environ["KUBECONFIG"] = str(out)
            settings.kubeconfig = str(out)
            logger.info("kubeconfig prepared (kind internal) at %s", out)
            return str(out)

    # Fallback: rewrite host kubeconfig localhost -> host.docker.internal
    candidates = [Path("/host-kube/config"), Path.home() / ".kube" / "config"]
    if settings.kubeconfig:
        candidates.insert(0, Path(settings.kubeconfig))
    src = next((p for p in candidates if p.is_file()), None)
    if not src:
        return None

    text = src.read_text(encoding="utf-8")
    fixed = text
    for host in ("127.0.0.1", "localhost", "0.0.0.0"):
        fixed = fixed.replace(f"https://{host}:", "https://host.docker.internal:")
    out.write_text(fixed, encoding="utf-8")
    os.environ["KUBECONFIG"] = str(out)
    settings.kubeconfig = str(out)
    logger.info("kubeconfig prepared (host rewrite) at %s", out)
    return str(out)


def cluster_reachable() -> bool:
    prepare_kubeconfig()
    try:
        proc = _run(["kubectl", "cluster-info"], timeout=10)
        return proc.returncode == 0
    except subprocess.TimeoutExpired:
        logger.warning("kubectl cluster-info timed out after 10 seconds")
        return False



def ensure_namespace(namespace: str) -> None:
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", namespace):
        raise ValueError("Invalid Kubernetes namespace name")
    proc = _run(["kubectl", "get", "namespace", namespace, "-o", "jsonpath={.status.phase}"], timeout=30)
    if proc.returncode != 0:
        error = (proc.stderr or proc.stdout or "").strip()
        # Do not turn an RBAC, credential, or API outage into a misleading
        # create attempt. Only a Kubernetes NotFound result is recoverable.
        if "notfound" not in error.replace(" ", "").lower() and "not found" not in error.lower():
            raise RuntimeError(f"Could not inspect staging namespace {namespace}: {error or 'kubectl failed'}")
        create = _run(["kubectl", "create", "namespace", namespace], timeout=30)
        if create.returncode != 0 and "alreadyexists" not in (create.stderr or "").replace(" ", "").lower():
            raise RuntimeError(f"Failed to create namespace {namespace}: {create.stderr or create.stdout}")
        proc = _run(["kubectl", "get", "namespace", namespace, "-o", "jsonpath={.status.phase}"], timeout=30)
    phase = (proc.stdout or "").strip()
    deadline = time.monotonic() + 30
    while phase and phase != "Active" and time.monotonic() < deadline:
        time.sleep(0.5)
        proc = _run(["kubectl", "get", "namespace", namespace, "-o", "jsonpath={.status.phase}"], timeout=10)
        if proc.returncode != 0:
            raise RuntimeError(f"Could not wait for staging namespace {namespace}: {proc.stderr or proc.stdout}")
        phase = (proc.stdout or "").strip()
    if phase and phase != "Active":
        raise RuntimeError(f"Staging namespace {namespace} did not become active within 30 seconds (phase: {phase})")
    if deployment_target() in {"remote", "k3s"}:
        quota = f"""apiVersion: v1
kind: ResourceQuota
metadata:
  name: codedeck-budget
  namespace: {namespace}
spec:
  hard:
    requests.cpu: "4"
    requests.memory: 8Gi
    limits.cpu: "8"
    limits.memory: 16Gi
    pods: "10"
    services: "10"
---
apiVersion: v1
kind: LimitRange
metadata:
  name: codedeck-defaults
  namespace: {namespace}
spec:
  limits:
    - type: Container
      defaultRequest:
        cpu: 100m
        memory: 128Mi
      default:
        cpu: 500m
        memory: 512Mi
      max:
        cpu: "2"
        memory: 4Gi
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", encoding="utf-8", delete=False) as stream:
            stream.write(quota)
            quota_file = stream.name
        try:
            applied = _run(["kubectl", "apply", "-f", quota_file], timeout=30)
            if applied.returncode:
                raise RuntimeError(f"Could not apply namespace resource limits: {applied.stderr or applied.stdout}")
        finally:
            Path(quota_file).unlink(missing_ok=True)


def _validate_remote_manifests(files: dict[str, str], namespace: str | None = None) -> dict[str, str]:
    """Reject cluster-wide and host escape primitives in untrusted manifests."""
    import yaml

    permitted_kinds = {
        "Deployment", "Service", "Ingress", "NetworkPolicy", "ConfigMap", "Secret", "ServiceAccount", "Role",
        "RoleBinding", "PersistentVolumeClaim",
    }

    def walk(value):
        if isinstance(value, dict):
            if value.get("hostPath"):
                raise ValueError("Remote deployment rejected a hostPath volume")
            if value.get("hostPort"):
                raise ValueError("Remote deployment rejected a hostPort")
            security = value.get("securityContext")
            if isinstance(security, dict) and security.get("privileged") is True:
                raise ValueError("Remote deployment rejected a privileged container")
            if isinstance(security, dict) and security.get("procMount") == "Unmasked":
                raise ValueError("Remote deployment rejected an unmasked proc mount")
            capabilities = value.get("capabilities")
            if isinstance(capabilities, dict) and capabilities.get("add"):
                raise ValueError("Remote deployment rejected added Linux capabilities")
            if value.get("hostNetwork") is True or value.get("hostPID") is True or value.get("hostIPC") is True:
                raise ValueError("Remote deployment rejected host namespace access")
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    normalized: dict[str, str] = {}
    for filename, content in files.items():
        documents = []
        for document in yaml.safe_load_all(content):
            if not document:
                continue
            kind = document.get("kind")
            if kind not in permitted_kinds:
                raise ValueError(f"Remote deployment rejected unsupported Kubernetes resource kind in {filename}: {kind}")
            if kind == "Role":
                for rule in document.get("rules", []):
                    if set(rule.get("apiGroups", [])) - {""} or set(rule.get("resources", [])) - {"pods", "services", "configmaps"} or set(rule.get("verbs", [])) - {"get", "list", "watch"}:
                        raise ValueError("Remote deployment rejected elevated namespace Role permissions")
            if kind == "RoleBinding" and document.get("roleRef", {}).get("kind") != "Role":
                raise ValueError("Remote deployment rejected RoleBinding to a cluster-wide role")
            walk(document)
            if namespace:
                # Manifests from public repositories commonly hard-code
                # `default` or a local namespace. The worker owns an isolated
                # namespace for this deployment, so pin every namespaced object
                # to that namespace before applying it.
                document.setdefault("metadata", {})["namespace"] = namespace
            documents.append(document)
        normalized[filename] = yaml.safe_dump_all(documents, sort_keys=False)
    return normalized


def apply_manifests(files: dict[str, str], namespace: str) -> None:
    if deployment_target() in {"remote", "k3s"}:
        files = _validate_remote_manifests(files, namespace)
    for name in files:
        if Path(name).name != name or "\\" in name or not name.lower().endswith((".yaml", ".yml")):
            raise ValueError(f"Invalid Kubernetes manifest filename: {name}")
    ensure_namespace(namespace)
    with tempfile.TemporaryDirectory(prefix="deploymind-k8s-") as tmp:
        tmp_path = Path(tmp)
        # The application may connect on boot, so make its ephemeral database
        # available before applying RBAC, application, and public Service.
        order = sorted(
            files.keys(),
            key=lambda n: 0 if "database" in n else 1 if "rbac" in n else 2,
        )
        for name in order:
            path = tmp_path / name
            path.write_text(files[name], encoding="utf-8")
            proc = _run(["kubectl", "apply", "-n", namespace, "-f", str(path)], timeout=120)
            if proc.returncode != 0:
                raise RuntimeError(f"kubectl apply failed for {name}: {proc.stderr or proc.stdout}")
            logger.info("applied %s", name)


@measured("kubernetes_rollout")
def wait_rollout(
    deployment: str,
    namespace: str,
    timeout_s: int = 300,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> str:
    """Wait for rollout to complete, aborting early if pods crash-loop."""
    import time

    TERMINAL_STATES = {"CrashLoopBackOff", "Error", "OOMKilled", "ImagePullBackOff", "ErrImagePull", "InvalidImageName"}
    deadline = time.time() + timeout_s
    poll_interval = 3
    started_at = time.monotonic()
    last_progress_at = 0.0

    while time.time() < deadline:
        if cancel_check and cancel_check():
            raise DeploymentCancelled("Staging deployment canceled while waiting for Kubernetes rollout.")
        # Check pod status for early exit on crash
        pod_proc = _run(
            ["kubectl", "get", "pods", "-n", namespace, "-l", f"app={deployment.removesuffix('-staging').removesuffix('-green').removesuffix('-blue')}",
             "-o", "jsonpath={range .items[*]}{.metadata.name}{'|'}{.status.containerStatuses[0].state.waiting.reason}{'|'}{.status.containerStatuses[0].state.terminated.reason}{'\\n'}{end}"],
            timeout=30,
        )
        pod_output = (pod_proc.stdout or "").strip()
        for line in pod_output.splitlines():
            parts = line.split("|")
            pod_name = parts[0].strip() if parts else ""
            waiting_reason = parts[1].strip() if len(parts) > 1 else ""
            terminated_reason = parts[2].strip() if len(parts) > 2 else ""
            crash_reason = waiting_reason or terminated_reason
            if crash_reason in TERMINAL_STATES:
                # Collect logs for actionable error
                log_proc = _run(["kubectl", "logs", "-n", namespace, pod_name, "--tail=60"], timeout=20)
                prev_log_proc = _run(["kubectl", "logs", "-n", namespace, pod_name, "--previous", "--tail=40"], timeout=20)
                logs = (log_proc.stdout or "").strip()
                prev_logs = (prev_log_proc.stdout or "").strip()
                command_warnings = [value.strip() for value in (log_proc.stderr, prev_log_proc.stderr) if value and value.strip()]
                detail = f"Pod {pod_name} is in {crash_reason}."
                if logs:
                    detail += f"\nContainer logs:\n{logs}"
                if prev_logs:
                    detail += f"\n\nPrevious container logs:\n{prev_logs}"
                if command_warnings:
                    warning_text = "\n".join(command_warnings)
                    detail += f"\n\nkubectl log retrieval warnings:\n{warning_text}"
                raise RuntimeError(f"Rollout failed (early exit): {detail[-3000:]}")

        # Try the standard rollout status check
        proc = _run(
            ["kubectl", "rollout", "status", f"deployment/{deployment}", "-n", namespace, "--timeout=1s"],
            timeout=30,
        )
        if proc.returncode == 0:
            logger.info("rollout complete for %s", deployment)
            return (proc.stdout or "").strip() or "rollout complete"

        remaining = int(deadline - time.time())
        logger.info("waiting for rollout of %s (%ds remaining)...", deployment, remaining)
        elapsed = time.monotonic() - started_at
        if progress_callback and elapsed - last_progress_at >= 10:
            progress_callback(f"{deployment} is still starting ({int(elapsed)}s elapsed)")
            last_progress_at = elapsed
        # Keep cancellation responsive while waiting for the next rollout poll.
        for _ in range(poll_interval):
            if cancel_check and cancel_check():
                raise DeploymentCancelled("Staging deployment canceled while waiting for Kubernetes rollout.")
            time.sleep(1)

    # Do not start another full-length rollout wait here. The polling deadline
    # has already elapsed, and a second timeout-sized kubectl call made
    # cancellation appear hung for several more minutes.
    proc = _run(
        ["kubectl", "rollout", "status", f"deployment/{deployment}", "-n", namespace, "--timeout=1s"],
        timeout=5,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        pod_proc = _run(
            ["kubectl", "get", "pods", "-n", namespace, "-l", f"app={deployment.removesuffix('-staging').removesuffix('-green').removesuffix('-blue')}", "-o", "wide"],
            timeout=20,
        )
        pods = (pod_proc.stdout or pod_proc.stderr or "").strip()
        pod_names = re.findall(r"^([^\s]+)", pods, flags=re.MULTILINE)
        logs = ""
        # A Pending pod has no running container, so logs are not available.
        # Capture Kubernetes events and PVC state to explain scheduling and
        # storage failures instead of presenting kubectl's stderr as app logs.
        if len(pod_names) > 1:
            for pod_name in pod_names[1:4]:
                log_proc = _run(["kubectl", "logs", "-n", namespace, pod_name, "--tail=60"], timeout=20)
                pod_logs = (log_proc.stdout or "").strip()
                if pod_logs:
                    logs += f"\n{pod_name}:\n{pod_logs}"
        event_proc = _run(
            ["kubectl", "get", "events", "-n", namespace, "--sort-by=.lastTimestamp", "-o", "wide"],
            timeout=20,
        )
        events = (event_proc.stdout or "").strip()
        pvc_proc = _run(["kubectl", "get", "pvc", "-n", namespace, "-o", "wide"], timeout=20)
        pvcs = (pvc_proc.stdout or "").strip()
        detail = f"Rollout failed: {out[-1600:]}"
        if pods:
            detail += f"\nPods:\n{pods[-1200:]}"
        pod_events = []
        for pod_name in pod_names[1:3]:
            event_result = _run(
                ["kubectl", "get", "events", "-n", namespace, "--field-selector", f"involvedObject.name={pod_name}",
                 "--sort-by=.lastTimestamp", "-o", "wide"],
                timeout=20,
            )
            diagnostic = (event_result.stdout or event_result.stderr or "").strip()
            if diagnostic and len(diagnostic.splitlines()) > 1:
                pod_events.append(f"Events for {pod_name}:\n{diagnostic[-1400:]}")
        if pod_events:
            events_text = "\n".join(pod_events)[-2800:]
            detail += f"\nPod scheduling events:\n{events_text}"
        if events:
            detail += f"\nRecent namespace events:\n{events[-2500:]}"
        if pvcs and len(pvcs.splitlines()) > 1:
            detail += f"\nPersistent volume claims:\n{pvcs[-1200:]}"
        if logs:
            detail += f"\nRunning container logs:\n{logs[-1800:]}"
        elif any("Pending" in line for line in pods.splitlines()):
            detail += "\nContainer logs are unavailable because the pod is still Pending; inspect the events and volume claim status above."
        raise RuntimeError(detail)
    logger.info("rollout complete for %s", deployment)
    return out.strip() or "rollout complete"


def get_deployment_status(deployment: str, namespace: str) -> dict:
    proc = _run(
        [
            "kubectl",
            "get",
            "deployment",
            deployment,
            "-n",
            namespace,
            "-o",
            "jsonpath={.status.readyReplicas}/{.status.replicas}|{.status.conditions[-1].type}={.status.conditions[-1].status}",
        ],
        timeout=30,
    )
    if proc.returncode != 0:
        return {
            "name": deployment,
            "ready": False,
            "detail": (proc.stderr or proc.stdout or "not found")[:500],
        }
    text = (proc.stdout or "").strip()
    ready_part, _, cond = text.partition("|")
    ready_s, _, desired_s = ready_part.partition("/")
    try:
        ready_n = int(ready_s or 0)
        desired_n = int(desired_s or 0)
    except ValueError:
        ready_n, desired_n = 0, 0
    return {
        "name": deployment,
        "ready": ready_n > 0 and ready_n >= desired_n,
        "ready_replicas": ready_n,
        "replicas": desired_n,
        "condition": cond,
        "detail": text,
    }


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def find_active_service(service: str, namespace: str) -> str:
    """Find the exact existing service name in the namespace (handling -staging or -green suffixes)."""
    for candidate in (service, f"{service}-staging", f"{service}-green", f"{service}-nodeport"):
        proc = _run(["kubectl", "get", "svc", candidate, "-n", namespace, "-o", "name"], timeout=5)
        if proc.returncode == 0 and proc.stdout.strip():
            return candidate
    return service


def get_service_port(service: str, namespace: str) -> int:
    proc = _run(
        [
            "kubectl", "get", "svc", service, "-n", namespace,
            "-o", "jsonpath={.spec.ports[0].port}"
        ], timeout=30
    )
    if proc.returncode == 0 and proc.stdout.strip().isdigit():
        return int(proc.stdout.strip())
    return 80


def cleanup_namespace_resources(namespace: str) -> dict:
    """Delete namespaced app resources while retaining PVCs and namespace data."""
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", namespace):
        raise ValueError("Invalid deployment namespace")
    kinds = "horizontalpodautoscalers,deployments,services,ingresses,configmaps,secrets,networkpolicies,serviceaccounts,roles,rolebindings,resourcequotas,limitranges,jobs,cronjobs"
    proc = _run(["kubectl", "delete", kinds, "--all", "-n", namespace, "--ignore-not-found=true", "--wait=true", "--timeout=60s"], timeout=75)
    if proc.returncode:
        raise RuntimeError((proc.stderr or proc.stdout or "Resource cleanup failed")[-2000:])
    return {"namespace": namespace, "removed_kinds": kinds.split(","), "persistent_volume_claims_preserved": True, "message": (proc.stdout or "No owned resources remained").strip()[:1000]}


def validate_autoscaling_config(config: dict) -> dict:
    """Validate the deliberately small CPU/memory autoscaling contract."""
    if not isinstance(config, dict):
        raise ValueError("Autoscaling configuration must be an object")
    minimum, maximum = config.get("min_replicas"), config.get("max_replicas")
    cpu = config.get("target_cpu_utilization")
    memory = config.get("target_memory_utilization")
    def integer(value, field, low, high, optional=False):
        if value is None and optional:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ValueError(f"{field} must be an integer between {low} and {high}")
        return value
    minimum = integer(minimum, "min_replicas", 1, 8)
    maximum = integer(maximum, "max_replicas", 1, 8)
    if minimum > maximum:
        raise ValueError("min_replicas cannot exceed max_replicas")
    cpu = integer(cpu, "target_cpu_utilization", 10, 95)
    memory = integer(memory, "target_memory_utilization", 10, 95, optional=True)
    behavior = config.get("behavior") or {}
    if not isinstance(behavior, dict):
        raise ValueError("behavior must be an object")
    scale_up = integer(behavior.get("scale_up_stabilization_seconds", 0), "scale_up_stabilization_seconds", 0, 3600)
    scale_down = integer(behavior.get("scale_down_stabilization_seconds", 300), "scale_down_stabilization_seconds", 0, 3600)
    return {"min_replicas": minimum, "max_replicas": maximum, "target_cpu_utilization": cpu,
            "target_memory_utilization": memory,
            "behavior": {"scale_up_stabilization_seconds": scale_up, "scale_down_stabilization_seconds": scale_down}}


def _autoscaling_client():
    prepare_kubeconfig()
    from app.services.kubernetes_monitor import _load_client
    return _load_client()


def apply_autoscaler(namespace: str, deployment_name: str, deployment_id: int, config: dict,
                     previous_original_replicas: int | None = None) -> dict:
    """Create/update one CodeDeck-owned HPA after checking metrics and pod requests."""
    import re
    from kubernetes.client.rest import ApiException

    config = validate_autoscaling_config(config)
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", namespace) or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", deployment_name):
        raise ValueError("Invalid namespace or deployment name")
    client = _autoscaling_client()
    apps = client.AppsV1Api()
    core = client.CoreV1Api()
    autoscaling = client.AutoscalingV2Api()
    custom = client.CustomObjectsApi()
    try:
        autoscaling.get_api_resources(_request_timeout=10)
    except Exception as exc:
        raise RuntimeError("Kubernetes autoscaling/v2 API is unavailable") from exc
    try:
        custom.list_namespaced_custom_object("metrics.k8s.io", "v1beta1", namespace, "pods", limit=1, _request_timeout=10)
    except Exception as exc:
        raise RuntimeError("Metrics Server is unavailable; CPU and memory HPA metrics cannot be read") from exc
    workload = apps.read_namespaced_deployment(deployment_name, namespace, _request_timeout=10)
    containers = (workload.spec.template.spec.containers or [])
    if not containers:
        raise ValueError("Target deployment has no application containers")
    required = {"cpu"} | ({"memory"} if config["target_memory_utilization"] is not None else set())
    missing = [container.name for container in containers
               if not container.resources or not container.resources.requests
               or not required.issubset(container.resources.requests.keys())]
    if missing:
        raise ValueError("Resource requests are required for CPU and selected memory targets on every container: " + ", ".join(missing))
    try:
        quota = core.read_namespaced_resource_quota("codedeck-budget", namespace, _request_timeout=10)
        pod_limit = (quota.status.hard or {}).get("pods")
        if pod_limit:
            hard_limit = int(pod_limit)
            selector = workload.spec.selector.match_labels or {}
            if not selector:
                raise ValueError("Cannot verify namespace pod quota because the target Deployment has no label selector")
            all_pods = core.list_namespaced_pod(namespace, _request_timeout=10).items
            other_pods = sum(1 for pod in all_pods if not all((pod.metadata.labels or {}).get(key) == value for key, value in selector.items())
                             and getattr(pod.status, "phase", None) not in {"Succeeded", "Failed"})
            if config["max_replicas"] + other_pods > hard_limit:
                raise ValueError(f"max_replicas plus existing supporting pods exceeds this namespace's {hard_limit}-pod quota")
    except ApiException as exc:
        if exc.status != 404:
            raise
    hpa_name = f"codedeck-{deployment_id}-autoscaler"
    existing = None
    try:
        existing = autoscaling.read_namespaced_horizontal_pod_autoscaler(hpa_name, namespace, _request_timeout=10)
        labels = existing.metadata.labels or {}
        if labels.get("app.kubernetes.io/managed-by") != "codedeck" or labels.get("codedeck.io/deployment-id") != str(deployment_id):
            raise RuntimeError("An HPA with this name exists but is not owned by this deployment")
        saved = (existing.metadata.annotations or {}).get("codedeck.io/original-replicas")
        original = previous_original_replicas if previous_original_replicas is not None else int(saved) if saved and saved.isdigit() else (workload.spec.replicas or 1)
    except ApiException as exc:
        if exc.status != 404:
            raise
        original = workload.spec.replicas or 1
    metrics = [{"type": "Resource", "resource": {"name": "cpu", "target": {"type": "Utilization", "averageUtilization": config["target_cpu_utilization"]}}}]
    if config["target_memory_utilization"] is not None:
        metrics.append({"type": "Resource", "resource": {"name": "memory", "target": {"type": "Utilization", "averageUtilization": config["target_memory_utilization"]}}})
    behavior = config["behavior"]
    manifest = {"apiVersion": "autoscaling/v2", "kind": "HorizontalPodAutoscaler",
                "metadata": {"name": hpa_name, "namespace": namespace,
                             "labels": {"app.kubernetes.io/managed-by": "codedeck", "codedeck.io/deployment-id": str(deployment_id)},
                             "annotations": {"codedeck.io/original-replicas": str(original)}},
                "spec": {"scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": deployment_name},
                         "minReplicas": config["min_replicas"], "maxReplicas": config["max_replicas"], "metrics": metrics,
                         "behavior": {"scaleUp": {"stabilizationWindowSeconds": behavior["scale_up_stabilization_seconds"],
                                                    "selectPolicy": "Max", "policies": [{"type": "Pods", "value": 2, "periodSeconds": 60}]},
                                      "scaleDown": {"stabilizationWindowSeconds": behavior["scale_down_stabilization_seconds"],
                                                      "selectPolicy": "Min", "policies": [{"type": "Pods", "value": 1, "periodSeconds": 60}]}}}}
    if existing:
        autoscaling.patch_namespaced_horizontal_pod_autoscaler(hpa_name, namespace, manifest, _request_timeout=15)
        operation = "updated"
    else:
        autoscaling.create_namespaced_horizontal_pod_autoscaler(namespace, manifest, _request_timeout=15)
        operation = "created"
    return {"name": hpa_name, "namespace": namespace, "deployment_name": deployment_name,
            "operation": operation, "original_replicas": original, "config": config,
            "message": f"Autoscaler {operation}; Kubernetes now owns replica count within the configured range."}


def remove_autoscaler(namespace: str, deployment_name: str, deployment_id: int, original_replicas: int | None) -> dict:
    """Delete only the identified CodeDeck HPA, then restore the saved manual replica count."""
    import re
    from kubernetes.client.rest import ApiException

    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", namespace) or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", deployment_name):
        raise ValueError("Invalid namespace or deployment name")
    client = _autoscaling_client()
    autoscaling = client.AutoscalingV2Api()
    apps = client.AppsV1Api()
    hpa_name = f"codedeck-{deployment_id}-autoscaler"
    try:
        hpa = autoscaling.read_namespaced_horizontal_pod_autoscaler(hpa_name, namespace, _request_timeout=10)
    except ApiException as exc:
        if exc.status == 404:
            if original_replicas is not None:
                apps.patch_namespaced_deployment_scale(deployment_name, namespace, {"spec": {"replicas": original_replicas}}, _request_timeout=15)
            return {"name": hpa_name, "namespace": namespace, "operation": "already-absent", "restored_replicas": original_replicas, "message": "Autoscaler was already absent; the saved replica count was restored." if original_replicas is not None else "Autoscaler was already absent."}
        raise
    labels = hpa.metadata.labels or {}
    if labels.get("app.kubernetes.io/managed-by") != "codedeck" or labels.get("codedeck.io/deployment-id") != str(deployment_id):
        raise RuntimeError("Refusing to remove an autoscaler not owned by this deployment")
    annotation_replicas = (hpa.metadata.annotations or {}).get("codedeck.io/original-replicas")
    restore = original_replicas if original_replicas is not None else int(annotation_replicas) if annotation_replicas and annotation_replicas.isdigit() else None
    autoscaling.delete_namespaced_horizontal_pod_autoscaler(hpa_name, namespace, body=client.V1DeleteOptions(), _request_timeout=15)
    if restore is not None:
        apps.patch_namespaced_deployment_scale(deployment_name, namespace, {"spec": {"replicas": restore}}, _request_timeout=15)
    return {"name": hpa_name, "namespace": namespace, "operation": "removed", "restored_replicas": restore,
            "message": "Autoscaler removed; the recorded manual replica count was restored." if restore is not None else "Autoscaler removed; no saved manual replica count was available."}


class PortForwardManager:
    def __init__(self):
        self._processes: dict[str, tuple[int, subprocess.Popen]] = {}

    def get_port(self, service: str, namespace: str) -> int:
        active_service = find_active_service(service, namespace)
        key = f"{namespace}/{active_service}"
        if key in self._processes:
            port, proc = self._processes[key]
            if proc.poll() is None:
                for _ in range(3):
                    try:
                        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                            s.settimeout(0.5)
                            if s.connect_ex(("127.0.0.1", port)) == 0:
                                return port
                    except Exception:
                        pass
                    time.sleep(0.2)
                try:
                    proc.terminate()
                except Exception:
                    pass

        local_port = _free_port()
        svc_port = get_service_port(active_service, namespace)
        proc = subprocess.Popen(
            [
                "kubectl",
                "port-forward",
                "-n",
                namespace,
                f"svc/{active_service}",
                f"{local_port}:{svc_port}",
                "--address=0.0.0.0",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "KUBERC": "off", **({"KUBECONFIG": settings.kubeconfig} if settings.kubeconfig else {})},
        )
        deadline = time.time() + 2.0
        while time.time() < deadline:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(0.3)
                    if s.connect_ex(("127.0.0.1", local_port)) == 0:
                        break
            except Exception:
                pass
            time.sleep(0.2)

        self._processes[key] = (local_port, proc)
        return local_port


port_forward_manager = PortForwardManager()

@measured("smoke_test")
def _smoke_status_is_healthy(status_code: int) -> bool:
    """Treat a live HTTP response as a generic readiness signal.

    CodeDeck cannot know an arbitrary repository's public route.  Once the
    Kubernetes rollout is ready, an HTTP 4xx response from the service proves
    that its process, service routing and HTTP server are alive; it must not
    fail staging just because the repository has no ``/openapi.json`` or
    conventional health endpoint.  Server errors remain failures.
    """
    return 200 <= status_code < 500


def smoke_test(
    service: str,
    namespace: str,
    paths: list[str] | None = None,
    timeout_s: int = 60,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> dict:
    paths = paths or ["/docs", "/health", "/api/v1/utils/health-check", "/api/v1", "/", "/openapi.json"]
    local_port = _free_port()
    svc_port = get_service_port(service, namespace)
    pf = subprocess.Popen(
        [
            "kubectl",
            "port-forward",
            "-n",
            namespace,
            f"svc/{service}",
            f"{local_port}:{svc_port}",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "KUBERC": "off", **({"KUBECONFIG": settings.kubeconfig} if settings.kubeconfig else {})},
        start_new_session=(os.name != "nt"),
    )
    try:
        deadline = time.time() + timeout_s
        started_at = time.monotonic()
        last_progress_at = 0.0
        last_error = "smoke test did not succeed"
        while time.time() < deadline:
            if cancel_check and cancel_check():
                raise DeploymentCancelled("Staging deployment canceled while running smoke tests.")
            if pf.poll() is not None:
                err = pf.stderr.read() if pf.stderr else ""
                raise RuntimeError(f"port-forward exited early: {err}")
            time.sleep(1.5)
            elapsed = time.monotonic() - started_at
            if progress_callback and elapsed - last_progress_at >= 10:
                progress_callback(f"Still checking the staging endpoint ({int(elapsed)}s elapsed)")
                last_progress_at = elapsed
            for path in paths:
                url = f"http://127.0.0.1:{local_port}{path}"
                try:
                    # Preserve the original status: an auth redirect (for
                    # example, a server-rendered app redirecting `/` to its
                    # login page) is a valid responsive route, even if the
                    # generic probe cannot follow that app-specific login URL.
                    res = httpx.get(url, timeout=3.0, follow_redirects=False)
                    if _smoke_status_is_healthy(res.status_code):
                        logger.info("smoke test passed: %s -> %s", url, res.status_code)
                        return {
                            "status": "passed",
                            "url": url,
                            "status_code": res.status_code,
                            "message": (
                                f"Smoke test passed ({path} -> {res.status_code})"
                                if res.status_code < 400 else
                                f"Service is responsive ({path} -> {res.status_code}); no conventional health endpoint was found"
                            ),
                        }
                    last_error = f"{url} returned HTTP {res.status_code}; no smoke endpoint has passed yet"
                except Exception as exc:
                    last_error = str(exc)
        raise RuntimeError(last_error)
    finally:
        if pf.poll() is None:
            if os.name != "nt":
                try:
                    os.killpg(pf.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            else:
                pf.terminate()
            try:
                pf.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if os.name != "nt":
                    try:
                        os.killpg(pf.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    pf.kill()


def patch_manifests_for_local(
    files: dict[str, str],
    image: str,
    app_name: str,
    replicas: int = 1,
    env_vars: dict[str, str] | None = None,
) -> dict[str, str]:
    """Rewrite image and pull policy for kind; inject environment variables; use TCP probes with numeric ports."""
    import yaml
    patched: dict[str, str] = {}
    for name, content in files.items():
        if name.startswith("deployment"):
            docs = list(yaml.safe_load_all(content))
            for doc in docs:
                if not doc or doc.get("kind") != "Deployment":
                    continue
                spec = doc.get("spec", {})
                spec["replicas"] = replicas

                # For staging: remove version from selector so the renamed deployment
                # (-staging suffix) can still match pods without a version label conflict.
                selector = spec.get("selector", {})
                match_labels = selector.get("matchLabels", {})
                match_labels.pop("version", None)

                template = spec.get("template", {})
                template_meta = template.get("metadata", {})
                template_labels = template_meta.get("labels", {})
                template_labels.pop("version", None)

                template_spec = template.get("spec", {})

                # Relax pod-level security context so apps that write files on startup don't crash.
                pod_sec = template_spec.get("securityContext", {})
                pod_sec.pop("readOnlyRootFilesystem", None)
                # Keep runAsNonRoot / runAsUser only if the generated Dockerfile actually uses appuser
                pod_sec["runAsNonRoot"] = True
                pod_sec["runAsUser"] = 1000
                pod_sec["fsGroup"] = 1000
                template_spec["securityContext"] = pod_sec

                containers = template_spec.get("containers", [])
                for container in containers:
                    container["image"] = image
                    container["imagePullPolicy"] = "Never"

                    # Relax container-level security context – don't enforce readOnlyRootFilesystem
                    c_sec = container.get("securityContext", {})
                    c_sec.pop("readOnlyRootFilesystem", None)
                    c_sec["allowPrivilegeEscalation"] = False
                    c_sec["runAsNonRoot"] = True
                    c_sec["runAsUser"] = 1000
                    container["securityContext"] = c_sec

                    # Inject / merge environment variables
                    if env_vars:
                        existing_env = container.get("env") or []
                        env_map = {
                            item["name"]: dict(item)
                            for item in existing_env
                            if isinstance(item, dict) and "name" in item
                        }
                        # A repository manifest may explicitly set Spring's
                        # Mongo URI to localhost. In a Pod, localhost refers
                        # to that Pod, so staging must replace it with the
                        # namespace-local Mongo Service address.
                        mongo_env_keys = {
                            "SPRING_DATA_MONGODB_URI",
                            "SPRING_DATA_MONGODB_HOST",
                            "SPRING_DATA_MONGODB_PORT",
                            "SPRING_DATA_MONGODB_DATABASE",
                            "MONGODB_URI",
                            "MONGO_URI",
                            "MONGO_URL",
                            "MONGO_HOST",
                            "MONGODB_HOST",
                            "MONGO_PORT",
                            "MONGODB_PORT",
                            "MONGO_DATABASE",
                            "MONGODB_DATABASE",
                        }
                        force_mongo_service = "SPRING_DATA_MONGODB_URI" in env_vars
                        for k, v in env_vars.items():
                            if k not in env_map or (force_mongo_service and k in mongo_env_keys):
                                env_map[k] = {"name": k, "value": str(v)}
                        container["env"] = list(env_map.values())

                    # Determine numeric port for TCP probes (named ports are not always resolvable)
                    container_ports = container.get("ports", [])
                    probe_port = 8000  # safe fallback
                    if container_ports:
                        first_port = container_ports[0]
                        if isinstance(first_port, dict) and first_port.get("containerPort"):
                            probe_port = int(first_port["containerPort"])
                        elif isinstance(first_port, int):
                            probe_port = first_port

                    # Convert HTTP probes to TCP for local kind stability
                    # Use the numeric port so k8s can resolve it regardless of port naming.
                    if "readinessProbe" in container and "httpGet" in container["readinessProbe"]:
                        container["readinessProbe"] = {
                            "tcpSocket": {"port": probe_port},
                            "initialDelaySeconds": 10,
                            "periodSeconds": 5,
                            "failureThreshold": 6,
                        }
                    if "livenessProbe" in container and "httpGet" in container["livenessProbe"]:
                        container["livenessProbe"] = {
                            "tcpSocket": {"port": probe_port},
                            "initialDelaySeconds": 30,
                            "periodSeconds": 20,
                            "failureThreshold": 3,
                        }
            patched[name] = yaml.dump_all(docs, default_flow_style=False)
        else:
            patched[name] = content
    return patched


def patch_manifests_for_blue_green(
    files: dict[str, str],
    image: str,
    app_name: str,
    version: str = "green",
    replicas: int = 2,
    env_vars: dict[str, str] | None = None,
) -> dict[str, str]:
    """Patch manifests specifically for blue-green production deployment."""
    import yaml
    patched = patch_manifests_for_local(files, image=image, app_name=app_name, replicas=replicas, env_vars=env_vars)
    result: dict[str, str] = {}
    for name, content in patched.items():
        if name.startswith("deployment") or name.startswith("service"):
            docs = list(yaml.safe_load_all(content))
            for doc in docs:
                if not doc:
                    continue
                kind = doc.get("kind")
                if kind == "Deployment":
                    doc["metadata"]["name"] = f"{app_name}-{version}"
                    template_labels = doc.get("spec", {}).get("template", {}).get("metadata", {}).get("labels", {})
                    template_labels["version"] = version
                    
                    # Also update selector to match the new version
                    selector = doc.get("spec", {}).get("selector", {}).get("matchLabels", {})
                    selector["version"] = version
                elif kind == "Service":
                    selector = doc.get("spec", {}).get("selector", {})
                    if selector:
                        selector["version"] = version
            result[name] = yaml.dump_all(docs, default_flow_style=False)
        else:
            result[name] = content
    return result


def switch_traffic(app_name: str, namespace: str, version: str) -> str:
    """Switch Kubernetes Service selector to target version (blue or green)."""
    proc = _run(
        [
            "kubectl",
            "patch",
            "service",
            app_name,
            "-n",
            namespace,
            "-p",
            f'{{"spec":{{"selector":{{"version":"{version}"}}}}}}',
        ],
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to switch traffic to {version}: {proc.stderr or proc.stdout}")
    logger.info("switched service %s traffic to %s", app_name, version)
    return f"Traffic switched to {version}"


def get_active_version(app_name: str, namespace: str) -> str:
    """Get the version ('blue' or 'green') currently pointed to by the Service selector."""
    proc = _run(
        [
            "kubectl",
            "get",
            "service",
            app_name,
            "-n",
            namespace,
            "-o",
            "jsonpath={{.spec.selector.version}}",
        ],
        timeout=30,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return "blue"


def rollback(app_name: str, namespace: str) -> str:
    """Rollback traffic to blue version."""
    return switch_traffic(app_name, namespace, "blue")

