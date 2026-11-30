from app.services.failure_explanations import explain_deployment_failure


def test_pending_pod_failure_does_not_mislabel_kuberc_warning_as_container_logs():
    output = "kuberc: permission denied\nRollout timed out\nrealtimenotification-db-abc 0/1 Pending"
    explanation = explain_deployment_failure(output)
    assert explanation["category"] == "infrastructure"
    assert explanation["resource"] == "pod scheduling"
    assert "kuberc permission message is a kubectl preferences warning" in explanation["likely_cause"]
    assert "FailedScheduling" in explanation["recommended_action"]
    assert "Pending" in explanation["evidence"]


def test_scheduling_events_are_classified_only_from_actual_event_text():
    output = "Warning FailedScheduling 0/1 nodes are available: Insufficient cpu"
    explanation = explain_deployment_failure(output)
    assert explanation["category"] == "infrastructure"
    assert explanation["resource"] == "pod scheduling"
    assert "scheduler output" in explanation["likely_cause"]


def test_node_esm_missing_module_gives_a_repository_safe_fix_recommendation():
    output = (
        "Error [ERR_MODULE_NOT_FOUND]: Cannot find module '/app/src/utils/asyncHandler.js' "
        "imported from /app/src/controllers/user.controller.js"
    )
    explanation = explain_deployment_failure(output)
    assert explanation["category"] == "application_source"
    assert explanation["resource"] == "Node.js ESM import"
    assert explanation["suggestion_only"] is True
    assert explanation["auto_fix_available"] is False
    assert explanation["missing_module"] == "src/utils/asyncHandler.js"
    assert explanation["importer"] == "src/controllers/user.controller.js"
    assert "case-sensitive" in explanation["recommended_action"]


def test_unknown_error_preserves_evidence_and_does_not_invent_root_cause():
    output = "operation stopped"
    explanation = explain_deployment_failure(output)
    assert explanation["category"] == "undetermined"
    assert explanation["evidence"] == output
    assert "does not identify a specific cause" in explanation["likely_cause"]
