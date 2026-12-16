from service.integrations.bug_report_processor import BugReportProcessor


def test_artifact_result_reads_payload_result():
    artifact = {"artifact_type": "verification", "payload": {"result": {"ok": True, "exit_code": 0}}}
    assert BugReportProcessor._artifact_result(artifact) == {"ok": True, "exit_code": 0}


def test_artifact_result_falls_back_to_top_level_result_and_handles_junk():
    assert BugReportProcessor._artifact_result({"result": {"ok": False}}) == {"ok": False}
    assert BugReportProcessor._artifact_result({}) == {}
    assert BugReportProcessor._artifact_result(None) == {}


def test_high_risk_plans_are_detected():
    low = {"ordered_steps": [{"risk_level": "low"}, {"risk_level": "medium"}]}
    high = {"ordered_steps": [{"risk_level": "low"}, {"risk_level": "HIGH"}]}
    assert not BugReportProcessor._plan_is_high_risk(low)
    assert BugReportProcessor._plan_is_high_risk(high)
    assert not BugReportProcessor._plan_is_high_risk({})
