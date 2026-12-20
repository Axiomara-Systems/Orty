"""Bug report processor for Orty-Codey integration.

Orty manages the COMPLETE task lifecycle with ITERATIVE fix attempts:
1. Receive bug report
2. Submit to Codey for TRIAGE
3. Review triage results (confidence, subsystems)
4. ITERATIVE FIX ATTEMPTS (up to max_attempts):
   - Generate patch attempt (even low confidence - safe in clone)
   - Apply to cloned workspace
   - Run verification tests
   - If GREEN (tests pass) → complete and ready for merge
   - If RED (tests fail) → try different approach
5. Only mark COMPLETE when tests pass (GREEN)
6. Mark FAILED if all attempts fail

Orty is the supervisor - Codey is the worker.
Safety: All fixes in cloned workspace, original never at risk.
"""

import logging
from typing import Any
from enum import Enum

from service.integrations.codey_client import CodeyClient
from service.storage.bug_reports_repo import BugReportsRepository


logger = logging.getLogger(__name__)


class TaskPhase(Enum):
    """Task lifecycle phases managed by Orty."""
    TRIAGE = "triage"
    ITERATING = "iterating"  # Multiple fix attempts
    APPROVED = "approved"
    EXECUTION = "execution"
    VERIFICATION = "verification"
    COMPLETE = "complete"  # GREEN - tests passed
    FAILED = "failed"  # All attempts failed



# Codey's fix verdicts that mean "no proof", as opposed to "the fix broke something".
UNPROVEN_VERDICTS = {"unproven", "no_regression"}
UNPROVEN_STATUS = "fix_unproven"
NO_FIX_STATUS = "fix_not_found"


class BugReportProcessor:
    """Process bug reports with iterative fix attempts.

    Orty supervises each phase:
    - Triage: Codey analyzes bug
    - Iteration: Codey tries fixes in cloned workspace (safe)
    - Approval: Auto-approve for iteration
    - Execution: Codey applies patches to clone
    - Verification: Codey runs tests
    - Complete: Only if tests GREEN
    """

    def __init__(
        self,
        codey_client: CodeyClient,
        workspace_ref: str = "",
        bug_reports_repo: BugReportsRepository | None = None,
        auto_approve_low_risk: bool = True,
        notify_user_on_plan: bool = True,
        require_approval_for_high_risk: bool = True,
    ):
        """Initialize bug report processor.

        Args:
            codey_client: Codey HTTP client
            workspace_ref: Default workspace path for bug fixes
            bug_reports_repo: Repository for updating bug status
            auto_approve_low_risk: Auto-approve for iteration
            notify_user_on_plan: Notify user when plan is ready
            require_approval_for_high_risk: Require user approval for merge
        """
        self.codey_client = codey_client
        self.workspace_ref = workspace_ref
        self.bug_reports_repo = bug_reports_repo
        self.auto_approve_low_risk = auto_approve_low_risk
        self.notify_user_on_plan = notify_user_on_plan
        self.require_approval_for_high_risk = require_approval_for_high_risk

    def process_bug_lifecycle(
        self,
        report_id: str,
        title: str,
        summary: str,
        details: str,
        client_id: str,
        metadata: dict | None = None,
        max_attempts: int = 3,
        task_id: str | None = None,
    ) -> dict | None:
        """Process a bug through the COMPLETE Orty-supervised lifecycle.

        Pass task_id to continue a task that submit_to_codey already created.

        Lifecycle with ITERATION:
        1. Submit for TRIAGE
        2. Review triage (confidence, subsystems)
        3. ITERATIVE FIX ATTEMPTS (up to max_attempts):
           - Generate patch attempt (low confidence OK - safe in clone)
           - Apply to cloned workspace
           - Run verification tests
           - If GREEN → complete
           - If RED → try different approach
        4. Only mark COMPLETE when tests pass (GREEN)
        5. Mark FAILED if all attempts fail

        Args:
            report_id: Orty bug report ID
            title: Bug title
            summary: Bug summary
            details: Bug details
            client_id: Client ID
            metadata: Additional metadata
            max_attempts: Maximum fix attempts before giving up

        Returns:
            Final task status or None if failed
        """
        logger.info(f"Starting bug lifecycle for {report_id}: {title}")

        # Phase 1: Submit for TRIAGE
        logger.info(f"Phase 1: TRIAGE - Submitting {report_id} to Codey")
        if task_id is None:
            task = self._submit_for_triage(report_id, title, summary, details, client_id, metadata)

            if not task:
                logger.error(f"Failed to submit {report_id} for triage")
                return None

            task_id = task.get("task_id")
        self._update_bug_status(report_id, "in_triage", task_id)

        # Phase 2: Wait for and review triage results
        logger.info(f"Phase 2: Reviewing triage for {report_id}")
        triage_result = self._poll_for_triage(task_id)

        if not triage_result:
            logger.error(f"Failed to get triage result for {report_id}")
            return None

        confidence = triage_result.get("confidence", 0)
        logger.info(f"Triage complete: confidence={confidence:.0%}")

        # Codey refuses to plan below 75% confidence until its tracing has run
        # (contract 2.3.2), so run tracing first. Low confidence still proceeds:
        # fixes are only ever applied to Codey's isolated clone.
        if confidence < 0.75:
            logger.info(f"Confidence {confidence:.0%} is low; running Codey tracing")
            tracing = self.codey_client.execute_tracing(task_id, triage_result.get("tracing_plan") or {})
            if not tracing.ok:
                logger.warning(f"Tracing failed for {task_id}: {tracing.error or tracing.detail}")

        # Phase 3-5: ITERATIVE FIX ATTEMPTS
        logger.info(f"Phase 3-5: ITERATIVE FIX - Up to {max_attempts} attempts for {report_id}")

        last_verdict = ""
        reached_verification = False
        for attempt in range(1, max_attempts + 1):
            logger.info(f"=== Fix Attempt {attempt}/{max_attempts} for {report_id} ===")

            # Request fix plan with patch generation
            logger.info(f"Requesting fix plan (attempt {attempt})")
            plan_result = self._request_fix_plan(task_id, attempt=attempt, triage=triage_result)

            if not plan_result:
                logger.warning(f"Failed to get fix plan for attempt {attempt}")
                continue

            # Check if plan has patches
            patches = plan_result.get("patches", [])
            if not patches:
                logger.warning(f"No patches in plan for attempt {attempt}, trying different approach")
                continue

            # High-risk plans wait for the user; everything else is approved by Orty.
            if self.require_approval_for_high_risk and self._plan_is_high_risk(plan_result):
                logger.info(f"Plan for {report_id} is high risk; waiting for the user's approval")
                self._update_bug_status(report_id, "waiting_user_approval", task_id)
                return {
                    "report_id": report_id,
                    "task_id": task_id,
                    "final_phase": "waiting_user_approval",
                    "success": False,
                    "attempts": attempt,
                }

            logger.info(f"Approving plan for attempt {attempt}")
            self._approve_plan_auto(task_id)
            self._update_bug_status(report_id, "plan_approved", task_id)

            # Execute implementation
            logger.info(f"Executing fix (attempt {attempt})")
            execution_result = self._execute_implementation(task_id, plan_result)

            if not execution_result:
                logger.warning(f"Execution failed for attempt {attempt}")
                # Reset task status in Codey to allow re-planning
                self.codey_client.reset_task(task_id)
                self._update_bug_status(report_id, "triaged", task_id)
                continue

            # Check if execution was successful
            result_ok = self._artifact_result(execution_result).get("ok", False)
            if not result_ok:
                logger.warning(f"Patch application failed for attempt {attempt}")
                # Reset task status in Codey to allow re-planning
                self.codey_client.reset_task(task_id)
                self._update_bug_status(report_id, "triaged", task_id)
                continue

            reached_verification = True
            self._update_bug_status(report_id, "executing", task_id)

            # Run verification
            logger.info(f"Running verification (attempt {attempt})")
            verification_result = self._run_verification(task_id, execution_result)

            if verification_result and verification_result.get("passed"):
                # SUCCESS! Tests passed (GREEN)
                logger.info(f"✓ Attempt {attempt} PASSED verification (GREEN)!")
                self._update_bug_status(report_id, "fixed_verified", task_id)
                self._record_delivery(report_id, task_id)
                return {
                    "report_id": report_id,
                    "task_id": task_id,
                    "final_phase": TaskPhase.COMPLETE.value,
                    "success": True,
                    "attempts": attempt,
                }
            else:
                # FAILED (RED) - try different approach
                last_verdict = (verification_result or {}).get("verdict", "")
                logger.warning(f"✗ Attempt {attempt} FAILED verification ({last_verdict or 'RED'}), trying different approach")
                self._update_bug_status(report_id, "verification_failed_retry", task_id)

        # All attempts failed
        logger.error(f"✗ All {max_attempts} attempts failed for {report_id}")
        # A fix Codey could not prove is not the same as a fix that broke something: say which.
        if last_verdict in UNPROVEN_VERDICTS:
            final_status = UNPROVEN_STATUS
        elif not reached_verification:
            final_status = NO_FIX_STATUS   # no attempt produced a change that could even be applied and checked
        else:
            final_status = "fix_verification_failed"
        self._update_bug_status(report_id, final_status, task_id)
        return {
            "report_id": report_id,
            "task_id": task_id,
            "final_phase": TaskPhase.FAILED.value,
            "success": False,
            "attempts": max_attempts,
        }

    def submit_to_codey(
        self,
        report_id: str,
        title: str,
        summary: str,
        details: str,
        client_id: str,
        metadata: dict | None = None,
        source_created_at: int | None = None,
    ) -> dict | None:
        """Submit a bug to Codey for the initial triage task.

        API routes and conversational flows use this lightweight handoff path.
        The full iterative lifecycle remains available through
        ``process_bug_lifecycle()``.
        """
        del source_created_at
        task = self._submit_for_triage(
            report_id=report_id,
            title=title,
            summary=summary,
            details=details,
            client_id=client_id,
            metadata=metadata,
        )
        if task:
            # Record the hand-off so the report and the Codey task stay linked.
            self._update_bug_status(report_id, "in_codey_processing", task.get("task_id"))
        return task

    def _submit_for_triage(
        self,
        report_id: str,
        title: str,
        summary: str,
        details: str,
        client_id: str,
        metadata: dict | None = None,
    ) -> dict | None:
        """Submit bug for triage only (not full fix)."""
        description = f"{summary}\n\n{details}"
        workspace_ref = self.workspace_ref

        task_payload = {
            "orty_report_id": report_id,
            "orty_client_id": client_id,
            "metadata": metadata or {},
            "approval_mode": "orty_supervised",
            "lifecycle_phase": "triage",  # Only triage for now
        }

        response = self.codey_client.submit_bug_report(
            title=title,
            description=description,
            source_product="alfred",
            workspace_ref=workspace_ref,
            conversation_id=f"orty-bug-{report_id}",
            task_payload=task_payload,
            priority=self._infer_priority(summary, details),
        )

        if response.ok and response.task:
            task_id = response.task.get("task_id")
            logger.info(f"Bug {report_id} submitted for triage as task {task_id}")
            return response.task

        logger.error(f"Failed to submit {report_id} for triage: {response.error}")
        return None

    def _poll_for_triage(self, task_id: str, max_polls: int = 30, poll_interval: int = 4) -> dict | None:
        """Poll Codey for triage completion."""
        import time

        # First, trigger triage
        logger.info(f"Triggering triage for {task_id}")
        triage_response = self.codey_client._post(f"/tasks/{task_id}/triage", {})

        if not triage_response.ok:
            logger.warning(f"Failed to trigger triage: {triage_response.error}")

        for i in range(max_polls):
            task_response = self.codey_client.get_task(task_id)

            if not task_response.ok:
                logger.warning(f"Failed to get task {task_id} status")
                time.sleep(poll_interval)
                continue

            task = task_response.task
            status = task.get("status", "")

            if status == "triaged":
                logger.info(f"Triage complete for {task_id}")
                # Get triage artifact
                artifact_response = self.codey_client.get_artifact(task_id, "bug_triage")
                if artifact_response.ok and artifact_response.artifact:
                    return artifact_response.artifact.get("payload", {})

            time.sleep(poll_interval)

        # If we get here, check one more time - triage might have completed
        logger.info(f"Final check for {task_id}")
        task_response = self.codey_client.get_task(task_id)
        if task_response.ok and task_response.task.get("status") == "triaged":
            artifact_response = self.codey_client.get_artifact(task_id, "bug_triage")
            if artifact_response.ok and artifact_response.artifact:
                logger.info(f"Triage completed (late) for {task_id}")
                return artifact_response.artifact.get("payload", {})

        logger.error(f"Triage timeout for {task_id} after {max_polls * poll_interval}s")
        return None

    def _request_fix_plan(
        self,
        task_id: str,
        attempt: int = 1,
        triage: dict | None = None,
    ) -> dict | None:
        """Request fix plan from Codey with attempt number for iteration."""
        logger.info(f"Requesting fix plan for {task_id} (attempt {attempt})")

        # Call Codey's plan endpoint
        response = self.codey_client.plan_task(task_id)

        if response.ok and response.task:
            # Get plan artifact
            artifact_response = self.codey_client.get_artifact(task_id, "fix_plan")
            if artifact_response.ok and artifact_response.artifact:
                return artifact_response.artifact.get("payload", {})

        logger.error(f"Failed to get fix plan for {task_id}: {response.error if response else 'No response'}")
        return None

    @staticmethod
    def _plan_is_high_risk(plan: dict) -> bool:
        steps = plan.get("ordered_steps") or []
        return any(str(step.get("risk_level", "")).lower() == "high" for step in steps)

    def _approve_plan_auto(self, task_id: str) -> bool:
        """Auto-approve plan for iteration."""
        response = self.codey_client.approve_plan(task_id, approved_by="orty_supervisor")
        return response.ok

    def _execute_implementation(self, task_id: str, plan_result: dict) -> dict | None:
        """Execute the approved fix plan."""
        logger.info(f"Executing implementation for {task_id}")

        # Get patches from plan
        patches = plan_result.get("patches", [])

        if not patches:
            logger.warning(f"No patches in plan for {task_id}, cannot execute")
            return None

        response = self.codey_client.execute_task(task_id, patches=patches)

        if response.ok:
            return response.result

        logger.error(f"Execution failed for {task_id}: {response.error}")
        return None

    def _run_verification(self, task_id: str, execution_result: dict) -> dict | None:
        """Run verification tests."""
        logger.info(f"Running verification for {task_id}")

        response = self.codey_client.verify_task(task_id)

        if response.ok:
            # Codey answers with a verification artifact: payload.result holds the outcome.
            outcome = self._artifact_result(response.result or {})
            if outcome.get("ok"):
                return {"passed": True, "verdict": outcome.get("verdict", "verified")}
            if outcome:
                reason = outcome.get("error") or f"exit code {outcome.get('exit_code')}"
                return {"passed": False, "verdict": outcome.get("verdict", ""), "reason": str(reason)}

        logger.warning(f"Verification failed for {task_id}: {response.error or response.detail}")
        return {"passed": False, "reason": response.error or response.detail or "unknown"}

    @staticmethod
    def _artifact_result(artifact: dict) -> dict:
        """Return the `result` dict of a Codey artifact response (payload.result, or result)."""
        if not isinstance(artifact, dict):
            return {}
        payload = artifact.get("payload")
        if isinstance(payload, dict) and isinstance(payload.get("result"), dict):
            return payload["result"]
        result = artifact.get("result")
        return result if isinstance(result, dict) else {}

    def _record_delivery(self, report_id: str, task_id: str) -> None:
        """Remember where Codey put a verified fix (the pull request), so the reporter can be told."""
        if not self.bug_reports_repo or not hasattr(self.bug_reports_repo, "set_delivery"):
            return
        try:
            response = self.codey_client.get_artifact(task_id, "delivery")
            payload = (response.result or {}).get("payload", {}) if response.ok else {}
        except Exception as exc:  # telling the reporter is a courtesy; it must never undo a verified fix
            logger.warning(f"Could not read delivery for {task_id}: {exc}")
            return
        if payload:
            keep = {k: payload.get(k, "") for k in ("ok", "branch", "pr_url", "pr_error", "error", "bundle")}
            self.bug_reports_repo.set_delivery(report_id, keep)

    def _update_bug_status(self, report_id: str, status: str, codey_task_id: str | None) -> None:
        """Update bug report status in database."""
        if self.bug_reports_repo:
            self.bug_reports_repo.update_bug_status(report_id, status, codey_task_id)
            logger.debug(f"Bug {report_id} status updated to {status}")

    def _infer_priority(self, summary: str, details: str) -> str:
        """Infer bug priority from content."""
        text = (summary + " " + details).lower()

        critical_keywords = ["crash", "data loss", "security", "broken", "fails"]
        if any(kw in text for kw in critical_keywords):
            return "high"

        low_keywords = ["cosmetic", "typo", "minor", "suggestion"]
        if any(kw in text for kw in low_keywords):
            return "low"

        return "normal"
