"""Conservative failure summaries derived from persisted command and cluster output."""
from __future__ import annotations

import re


_NODE_ESM_MISSING_MODULE = re.compile(
    r"Cannot find module ['\"](?P<module>[^'\"]+)['\"] imported from (?P<importer>\S+)",
    re.IGNORECASE,
)


def _workspace_path(path: str) -> str:
    """Return a display-only repository-relative path from a container path."""
    normalized = path.replace("\\", "/")
    if normalized.startswith("/app/"):
        return normalized[len("/app/"):]
    return normalized.removeprefix("./")


def explain_deployment_failure(message: str | None, logs: list[dict] | None = None) -> dict:
    original = (message or "").strip()
    log_text = "\n".join(str(item.get("message", "")) for item in (logs or []) if isinstance(item, dict))
    evidence_text = "\n".join(part for part in (original, log_text) if part)
    lower = evidence_text.lower()
    result = {"source": "worker output rules", "suggestion_only": False,
              "category": "undetermined", "resource": None,
              "likely_cause": "The worker reported a failure, but available output does not identify a specific cause.",
              "evidence": original[:4000] or "No worker error text was persisted.",
              "recommended_action": "Inspect the full deployment logs and Kubernetes events before changing application or cluster configuration."}
    missing_module = _NODE_ESM_MISSING_MODULE.search(evidence_text)
    if missing_module:
        module_path = _workspace_path(missing_module.group("module"))
        importer_path = _workspace_path(missing_module.group("importer"))
        result.update(
            category="application_source",
            resource="Node.js ESM import",
            suggestion_only=True,
            auto_fix_available=False,
            missing_module=module_path,
            importer=importer_path,
            likely_cause=(
                f"The deployed commit imports {module_path} from {importer_path}, "
                "but that module is absent from the Linux container."
            ),
            recommended_action=(
                f"Verify that {module_path} is committed to the repository, then make the import in "
                f"{importer_path} match the file's exact path and letter casing. Linux containers are "
                "case-sensitive. If the source is TypeScript, build it and run the compiled output rather "
                "than importing an uncompiled JavaScript file."
            ),
            proposed_change=(
                f"Restore or commit {module_path}, or correct the import in {importer_path} to the exact "
                "repository filename before staging again."
            ),
        )
    elif "persistentvolumeclaim" in lower or "persistent volume claim" in lower or "unboundimmediate" in lower:
        result.update(category="storage", resource="persistent volume claim",
                      likely_cause="Kubernetes output identifies a storage claim that is not bound or available.",
                      recommended_action="Inspect the claim status, storage class, capacity, and provisioning events. Preserve existing volume data.")
    elif "failedscheduling" in lower or "0/" in lower and "nodes are available" in lower:
        result.update(category="infrastructure", resource="pod scheduling",
                      likely_cause="Kubernetes scheduler output reports that the pod could not be placed on an available node.",
                      recommended_action="Inspect the pod scheduling events for resource requests, node constraints, taints, and namespace quota. Follow the reported event reason.")
    elif "imagepullbackoff" in lower or "errimagepull" in lower:
        result.update(category="container_image", resource="container image",
                      likely_cause="Kubernetes could not pull the configured image.",
                      recommended_action="Check the persisted image reference, registry reachability, and image pull credentials.")
    elif "crashloopbackoff" in lower or "oomkilled" in lower:
        result.update(category="application_runtime", resource="pod container",
                      likely_cause="Kubernetes reports that the application container exited repeatedly or was terminated for memory use.",
                      recommended_action="Inspect the preserved container output and exit state, then compare runtime configuration and resource limits.")
    elif "exceededquota" in lower or "forbidden" in lower and "quota" in lower:
        result.update(category="infrastructure", resource="namespace resource quota",
                      likely_cause="Kubernetes rejected the deployment because the namespace quota was exceeded.",
                      recommended_action="Compare namespace quota with current usage and the workload's resource requests.")
    elif "kuberc:" in lower and "pending" in lower:
        result.update(category="infrastructure", resource="pod scheduling",
                      likely_cause="The pod remained Pending until the rollout timed out. The kuberc permission message is a kubectl preferences warning and does not explain why the scheduler left the pod unassigned.",
                      recommended_action="The updated worker disables kuberc preferences and captures pod scheduling details. Restart that worker and retry; if the pod remains Pending, follow the FailedScheduling or volume event included in the result.")
    elif "kuberc:" in lower:
        result.update(category="worker_configuration", resource="kubectl preferences",
                      likely_cause="The output contains a kubectl preferences-file warning; this alone does not explain a pod remaining Pending.",
                      recommended_action="The updated worker disables optional kuberc preferences. Retry with that worker; if the pod remains Pending, use the reported scheduler events and PVC status to diagnose readiness.")
    if "pending" in lower and result["category"] == "undetermined":
        result["likely_cause"] = "The pod remained Pending, but the persisted output does not include a scheduling or volume event that explains why."
        result["recommended_action"] = "Inspect pod describe output, namespace events, and PVC status; do not treat kubectl warning text as container logs."
    return result
