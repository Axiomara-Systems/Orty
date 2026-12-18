"""Work Orty's loop starts by itself, on a schedule, with nobody attached.

Each job is a handler for a queue item of its own kind. Jobs that need to tell a client something do not write to the
client directly: they queue a `notify_client` item, so every notification originates in the loop.
"""
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from service.loop.notifications import NotificationRepository
from service.storage.db import utc_now_iso

logger = logging.getLogger("orty.loop")

MEMORY_UPKEEP = "memory_upkeep"
BUG_WATCH = "bug_watch"
BOT_WATCH = "bot_watch"
NOTIFY_CLIENT = "notify_client"

QUEUE_KEEP_DAYS = 14
READ_NOTIFICATION_KEEP_DAYS = 30
MEMORY_SCAN_LIMIT = 500
BUG_SCAN_LIMIT = 200
UNSUBMITTED_AFTER = timedelta(hours=1)

# What the reporter is told when Codey's work on their bug reaches a point they care about.
BUG_NOTICES = {
    "fixed_verified": ("Your bug report was fixed", "The fix for '{title}' passed its tests and is ready for review."),
    "fix_verification_failed": ("Your bug report could not be fixed yet", "The attempts to fix '{title}' broke other tests or did not run, so no fix was accepted."),
    "fix_not_found": ("Your bug report needs a developer", "Codey could not produce a change for '{title}' that it could apply and check, so nothing was changed. It is left for a person to look at."),
    "fix_unproven": ("Your bug report has a possible fix that is not proven", "A change for '{title}' was written, but no test showed the bug itself, so it has not been accepted."),
    "waiting_user_approval": ("Your bug report needs your approval", "A plan for '{title}' is ready and is waiting for your approval."),
}


def bug_notice(report: dict) -> tuple[str, str] | None:
    """(title, body) the reporter should be told for this report's status, or None."""
    status = report.get("status")
    if status not in BUG_NOTICES:
        return None
    title, body = BUG_NOTICES[status]
    body = body.format(title=report["title"])
    if status == "fixed_verified":
        delivery = (report.get("metadata") or {}).get("delivery") or {}
        if delivery.get("pr_url"):
            body = f"The fix for '{report['title']}' passed verification. Pull request: {delivery['pr_url']}"
        elif delivery.get("ok"):
            body = f"The fix for '{report['title']}' passed verification and is on the branch {delivery.get('branch', '')}, with no pull request yet."
        elif delivery:
            body = f"The fix for '{report['title']}' passed verification but could not be delivered to the project yet."
    return title, body


def _as_epoch_ms(value: int) -> int:
    return value * 1000 if value < 100_000_000_000 else value  # seconds or milliseconds


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class LoopJobs:
    def __init__(
        self,
        *,
        queue,
        clients_repo,
        memory_records_repo,
        bug_reports_repo,
        bots_repo,
        notifications: NotificationRepository,
    ):
        self.queue = queue
        self.clients_repo = clients_repo
        self.memory_records_repo = memory_records_repo
        self.bug_reports_repo = bug_reports_repo
        self.bots_repo = bots_repo
        self.notifications = notifications

    def handlers(self) -> dict[str, Any]:
        return {
            MEMORY_UPKEEP: self.memory_upkeep,
            BUG_WATCH: self.bug_watch,
            BOT_WATCH: self.bot_watch,
            NOTIFY_CLIENT: self.notify_client,
        }

    # ---- notifications ------------------------------------------------------------

    def request_notification(self, *, client_id: str, kind: str, title: str, body: str, dedupe_key: str | None) -> bool:
        """Queue a notification unless the client already has it. Returns whether one was queued."""
        if dedupe_key is not None and self.notifications.exists(client_id, dedupe_key):
            return False
        self.queue.enqueue(
            source="loop:notify",
            kind=NOTIFY_CLIENT,
            payload={"client_id": client_id, "kind": kind, "title": title, "body": body, "dedupe_key": dedupe_key},
        )
        return True

    async def notify_client(self, item: dict) -> dict:
        payload = item["payload"]
        if not self.clients_repo.get_client(payload["client_id"]):
            raise ValueError("unknown client")
        created = self.notifications.create(
            client_id=payload["client_id"],
            kind=payload["kind"],
            title=payload["title"],
            body=payload["body"],
            dedupe_key=payload.get("dedupe_key"),
        )
        return {"created": created is not None}

    # ---- memory upkeep ------------------------------------------------------------

    async def memory_upkeep(self, item: dict) -> dict:
        """Retire expired memories and exact duplicates, and trim the loop's own finished work. Nothing is hard-deleted
        from memory: retired records are soft-deleted, as they are everywhere else."""
        now_ms = int(time.time() * 1000)
        expired = duplicates = 0
        for client in self.clients_repo.list_clients():
            for scope in ("user", "operational"):
                seen: set[tuple[str, str]] = set()
                records = self.memory_records_repo.list_records(
                    client_id=client["client_id"], scope=scope, limit=MEMORY_SCAN_LIMIT
                )  # newest first
                for record in records:
                    if record.get("is_pinned"):
                        continue
                    expires_at = record.get("expires_at")
                    if expires_at is not None and _as_epoch_ms(int(expires_at)) <= now_ms:
                        if self.memory_records_repo.soft_delete_record(record["record_id"]):
                            expired += 1
                        continue
                    if record.get("external_key"):
                        continue  # synced records are owned by their sync; it would only recreate them
                    key = (record.get("memory_type", ""), (record.get("content") or "").strip())
                    if key in seen:
                        if self.memory_records_repo.soft_delete_record(record["record_id"]):
                            duplicates += 1
                    else:
                        seen.add(key)
        now = datetime.now(timezone.utc)
        queue_pruned = self.queue.prune_finished((now - timedelta(days=QUEUE_KEEP_DAYS)).isoformat())
        notifications_pruned = self.notifications.prune_read((now - timedelta(days=READ_NOTIFICATION_KEEP_DAYS)).isoformat())
        return {
            "expired": expired,
            "duplicates": duplicates,
            "queue_pruned": queue_pruned,
            "notifications_pruned": notifications_pruned,
        }

    # ---- bug reports ----------------------------------------------------------------

    async def bug_watch(self, item: dict) -> dict:
        """Tell reporters when their bug reaches a point they care about, and count reports Codey never received.
        It does not start Codey work: submission stays with the report endpoint and the autorun setting."""
        notified = unsubmitted = 0
        now = datetime.now(timezone.utc)
        for report in self.bug_reports_repo.list_reports(limit=BUG_SCAN_LIMIT):
            status = report.get("status")
            notice = bug_notice(report)
            if notice:
                title, body = notice
                if self.request_notification(
                    client_id=report["client_id"],
                    kind="bug_report",
                    title=title,
                    body=body,
                    dedupe_key=f"bug:{report['report_id']}:{status}",
                ):
                    notified += 1
            elif not report.get("codey_task_id"):
                created = _parse_iso(report.get("created_at"))
                if created and now - created > UNSUBMITTED_AFTER:
                    unsubmitted += 1
        return {"scanned": True, "notices_requested": notified, "unsubmitted": unsubmitted}

    # ---- bots ---------------------------------------------------------------------------

    async def bot_watch(self, item: dict) -> dict:
        """Count bots by status and tell an owner once when their bot has errored. It never starts or stops a bot."""
        census: dict[str, int] = {}
        notified = 0
        for bot in self.bots_repo.list_bots(limit=200):
            status = bot.get("status", "unknown")
            census[status] = census.get(status, 0) + 1
            if status == "error":
                if self.request_notification(
                    client_id=bot["owner_client_id"],
                    kind="bot",
                    title="One of your bots hit an error",
                    body=f"Your {bot['bot_type']} bot stopped with an error.",
                    dedupe_key=f"bot:{bot['bot_id']}:error",
                ):
                    notified += 1
        return {"census": census, "notices_requested": notified}
