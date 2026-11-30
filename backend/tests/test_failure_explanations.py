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


def test_unknown_error_preserves_evidence_and_does_not_invent_root_cause():
    output = "operation stopped"
    explanation = explain_deployment_failure(output)
    assert explanation["category"] == "undetermined"
    assert explanation["evidence"] == output
    assert "does not identify a specific cause" in explanation["likely_cause"]
