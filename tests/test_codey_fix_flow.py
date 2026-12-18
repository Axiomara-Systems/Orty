import json
import sqlite3

from service.integrations.bug_report_processor import BugReportProcessor, UNPROVEN_VERDICTS
from service.integrations.codey_client import CodeyClient
from service.loop.jobs import bug_notice


class Response:
    def __init__(self, ok=True, result=None, error=None, detail=None):
        self.ok, self.result, self.error, self.detail = ok, result, error, detail


def processor(verify_result):
    p = object.__new__(BugReportProcessor)
    p.codey_client = type("C", (), {"verify_task": lambda self, task_id: verify_result})()
    return p


def test_a_verified_fix_keeps_its_verdict():
    out = processor(Response(result={"payload": {"result": {"ok": True, "verdict": "verified"}}}))._run_verification("t", {})
    assert out == {"passed": True, "verdict": "verified"}


def test_an_unproven_fix_is_not_passed_and_says_why():
    outcome = {"ok": False, "verdict": "unproven", "error": "no test exercises the changed code"}
    out = processor(Response(result={"payload": {"result": outcome}}))._run_verification("t", {})
    assert out == {"passed": False, "verdict": "unproven", "reason": "no test exercises the changed code"}
    assert "unproven" in UNPROVEN_VERDICTS and "regressed" not in UNPROVEN_VERDICTS


def test_verify_task_defaults_to_the_fix_method_and_can_keep_the_old_one(monkeypatch):
    sent = []
    client = object.__new__(CodeyClient)
    client._post = lambda path, body, timeout_seconds=None: sent.append((path, body)) or Response()
    monkeypatch.delenv("ORTY_CODEY_VERIFY_METHOD", raising=False)
    client.verify_task("t1")
    assert sent[-1] == ("/tasks/t1/verify", {"command_type": "fix", "command": ""})
    monkeypatch.setenv("ORTY_CODEY_VERIFY_METHOD", "test")
    client.verify_task("t1")
    assert sent[-1][1] == {"command_type": "test", "command": "python -m pytest -q"}
    client.verify_task("t1", method="fix")
    assert sent[-1][1]["command_type"] == "fix"


def report(status, delivery=None):
    return {"status": status, "title": "Mic button does nothing", "metadata": {"delivery": delivery} if delivery else {}}


def test_notices_say_what_really_happened():
    pr = bug_notice(report("fixed_verified", {"ok": True, "branch": "codey/fix-1", "pr_url": "https://github.com/o/r/pull/9"}))
    assert "https://github.com/o/r/pull/9" in pr[1]
    assert "no pull request yet" in bug_notice(report("fixed_verified", {"ok": True, "branch": "codey/fix-1", "pr_url": ""}))[1]
    assert "could not be delivered" in bug_notice(report("fixed_verified", {"ok": False, "error": "denied"}))[1]
    assert "ready for review" in bug_notice(report("fixed_verified"))[1]
    assert "not proven" in bug_notice(report("fix_unproven"))[0]
    assert "could not be fixed yet" in bug_notice(report("fix_verification_failed"))[0]
    assert bug_notice(report("pending")) is None


def test_the_repo_records_delivery_inside_metadata(tmp_path):
    from service.storage.bug_reports_repo import BugReportsRepository
    from service.storage.clients_repo import ClientsRepository
    from service.storage.db import build_database
    db = build_database(str(tmp_path / "t.db"))
    clients = ClientsRepository(db)
    client = clients.create_client(name="t") if hasattr(clients, "create_client") else None
    repo = BugReportsRepository(db)
    created = repo.create_report(client_id=(client or {}).get("client_id", "c"), client="t", source="test", title="Mic",
                                 summary="s", details="d", metadata={"a": "1"})
    repo.set_delivery(created["report_id"], {"ok": True, "branch": "codey/fix-1", "pr_url": "https://x/pull/1"})
    got = [r for r in repo.list_reports(limit=10) if r["report_id"] == created["report_id"]][0]
    assert got["metadata"]["a"] == "1"
    assert got["metadata"]["delivery"]["pr_url"] == "https://x/pull/1"
    repo.set_delivery("missing-id", {"ok": False})   # an unknown report is ignored, not an error


def test_a_lifecycle_where_no_attempt_yields_a_patch_ends_as_fix_not_found():
    statuses = []
    p = object.__new__(BugReportProcessor)
    p.require_approval_for_high_risk = True
    p.codey_client = type("C", (), {"execute_tracing": lambda self, *a: Response()})()
    p._update_bug_status = lambda report_id, status, task_id: statuses.append(status)
    p._poll_for_triage = lambda task_id: {"confidence": 0.9}
    p._request_fix_plan = lambda task_id, attempt=1, triage=None: {"patches": []}   # Codey refused every invented patch
    out = p.process_bug_lifecycle("r1", "t", "s", "d", "c", task_id="task1")
    assert out["success"] is False
    assert statuses[-1] == "fix_not_found"
    assert "needs a developer" in bug_notice(report("fix_not_found"))[0]
