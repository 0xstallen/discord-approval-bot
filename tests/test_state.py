"""State-machine tests (stdlib unittest, no Discord connection needed).

Run:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import unittest
from datetime import timedelta

from bot.state import WorkflowDB, WorkflowError, utcnow


class WorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = WorkflowDB(":memory:", token_ttl_hours=24)

    def tearDown(self) -> None:
        self.db.close()

    def _approved_by_manager(self):
        item, _ = self.db.create_item("Galaxy clip", "finder-1", actor="mgr", actor_role="manager")
        self.db.submit(item.id, "finder-1", "assignee", "first cut")
        item, _ = self.db.manager_review(item.id, "mgr", "manager", approved=True, note="looks good")
        return item

    def test_happy_path(self) -> None:
        item, created = self.db.create_item("Galaxy clip", "finder-1", actor="mgr", actor_role="manager")
        self.assertTrue(created)
        self.assertEqual(item.state, "ASSIGNED")
        item, _ = self.db.submit(item.id, "finder-1", "assignee")
        self.assertEqual(item.state, "SUBMITTED")
        item, _ = self.db.start_review(item.id, "mgr", "manager")
        self.assertEqual(item.state, "IN_REVIEW")
        item, _ = self.db.manager_review(item.id, "mgr", "manager", approved=True)
        self.assertEqual(item.state, "MANAGER_APPROVED")
        self.assertTrue(item.approval_token)
        item, _ = self.db.owner_review(
            item.id, "owner-1", "owner", approved=True,
            expected_version=item.version, approval_token=item.approval_token,
        )
        self.assertEqual(item.state, "OWNER_APPROVED")
        item, _ = self.db.deliver(item.id, "mgr", "manager")
        self.assertEqual(item.state, "DELIVERED")
        actions = [e["action"] for e in self.db.history(item.id)]
        self.assertEqual(actions, ["create", "submit", "start_review", "manager_approve",
                                   "owner_approve", "deliver"])

    def test_duplicate_interaction_is_idempotent(self) -> None:
        item, _ = self.db.create_item("T", "finder-1", actor="mgr", actor_role="manager",
                                      action_key="interaction:1")
        again, created = self.db.create_item("T", "finder-1", actor="mgr", actor_role="manager",
                                             action_key="interaction:1")
        self.assertFalse(created)
        self.assertEqual(again.id, item.id)
        self.db.submit(item.id, "finder-1", "assignee", action_key="interaction:2")
        _, applied = self.db.submit(item.id, "finder-1", "assignee", action_key="interaction:2")
        self.assertFalse(applied)
        self.assertEqual(sum(1 for e in self.db.history(item.id) if e["action"] == "submit"), 1)

    def test_stale_version_rejected(self) -> None:
        item = self._approved_by_manager()
        old_version, old_token = item.version, item.approval_token
        # Owner sends it back; finder resubmits; manager approves again.
        self.db.owner_review(
            item.id, "owner-1", "owner", approved=False,
            expected_version=old_version, approval_token=old_token,
        )
        self.db.submit(item.id, "finder-1", "assignee", "fixed cut")
        item, _ = self.db.manager_review(item.id, "mgr", "manager", approved=True)
        self.assertGreater(item.version, old_version)
        # Buttons from the first handoff carry the old version/token: rejected as stale.
        with self.assertRaises(WorkflowError) as ctx:
            self.db.owner_review(
                item.id, "owner-1", "owner", approved=True,
                expected_version=old_version, approval_token=old_token,
            )
        self.assertEqual(ctx.exception.code, "stale")

    def test_stale_token_rejected(self) -> None:
        item = self._approved_by_manager()
        with self.assertRaises(WorkflowError) as ctx:
            self.db.owner_review(
                item.id, "owner-1", "owner", approved=True,
                expected_version=item.version, approval_token="wrong-token",
            )
        self.assertEqual(ctx.exception.code, "stale")

    def test_expired_token_rejected(self) -> None:
        self.db.close()
        self.db = WorkflowDB(":memory:", token_ttl_hours=0)
        item = self._approved_by_manager()
        with self.assertRaises(WorkflowError) as ctx:
            self.db.owner_review(
                item.id, "owner-1", "owner", approved=True,
                expected_version=item.version, approval_token=item.approval_token,
            )
        self.assertEqual(ctx.exception.code, "stale")

    def test_second_owner_click_invalid_state(self) -> None:
        item = self._approved_by_manager()
        self.db.owner_review(
            item.id, "owner-1", "owner", approved=True,
            expected_version=item.version, approval_token=item.approval_token,
            action_key="interaction:10",
        )
        with self.assertRaises(WorkflowError) as ctx:
            self.db.owner_review(
                item.id, "owner-1", "owner", approved=True,
                expected_version=item.version, approval_token=item.approval_token,
                action_key="interaction:11",
            )
        self.assertEqual(ctx.exception.code, "invalid_state")

    def test_role_checks(self) -> None:
        item, _ = self.db.create_item("T", "finder-1", actor="mgr", actor_role="manager")
        with self.assertRaises(WorkflowError) as ctx:
            self.db.submit(item.id, "finder-2", "assignee")
        self.assertEqual(ctx.exception.code, "forbidden")
        with self.assertRaises(WorkflowError) as ctx:
            self.db.create_item("X", "finder-1", actor="rand", actor_role="assignee")
        self.db.submit(item.id, "finder-1", "assignee")
        with self.assertRaises(WorkflowError) as ctx:
            self.db.manager_review(item.id, "finder-1", "assignee", approved=True)
        self.assertEqual(ctx.exception.code, "forbidden")
        item, _ = self.db.manager_review(item.id, "mgr", "manager", approved=True)
        with self.assertRaises(WorkflowError) as ctx:
            self.db.owner_review(item.id, "mgr", "manager", approved=True,
                                 expected_version=item.version, approval_token=item.approval_token)
        self.assertEqual(ctx.exception.code, "forbidden")

    def test_reminders_due_once(self) -> None:
        past = utcnow() - timedelta(hours=1)
        self.db.create_item("Late clip", "finder-1", actor="mgr", actor_role="manager", due_at=past)
        due = self.db.due_reminders()
        self.assertEqual(len(due), 1)
        self.db.mark_reminder_sent(due[0].id)
        self.assertEqual(self.db.due_reminders(), [])

    def test_create_rejects_empty_title(self) -> None:
        with self.assertRaises(WorkflowError) as ctx:
            self.db.create_item("   ", "finder-1")
        self.assertEqual(ctx.exception.code, "invalid_title")


if __name__ == "__main__":
    unittest.main()
