"""End-to-end CLI demo of the workflow state machine (no Discord needed).

Run:  python demo.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bot.state import WorkflowDB, WorkflowError


def main() -> None:
    db = WorkflowDB(":memory:", token_ttl_hours=24)
    item, _ = db.create_item("The star that died before Brazil existed", "finder-1",
                             actor="manager-1", actor_role="manager", action_key="demo:create")
    print(f"created #{item.id} -> {item.state}")

    item, _ = db.submit(item.id, "finder-1", "assignee", "5 clips attached", action_key="demo:submit")
    print(f"submitted -> {item.state}")

    item, _ = db.manager_review(item.id, "manager-1", "manager", approved=True,
                                note="ready for owner", action_key="demo:review")
    print(f"manager approved -> {item.state} (v{item.version}, token issued)")

    # Simulate a double click with the same interaction id: second call is a no-op.
    item, applied = db.owner_review(
        item.id, "owner-1", "owner", approved=True,
        expected_version=item.version, approval_token=item.approval_token,
        action_key="demo:owner-click",
    )
    print(f"owner approved -> {item.state} (applied={applied})")
    _, applied_again = db.owner_review(
        item.id, "owner-1", "owner", approved=True,
        expected_version=item.version, approval_token=item.approval_token,
        action_key="demo:owner-click",
    )
    print(f"duplicate click ignored -> applied={applied_again}")

    # Simulate a stale approval against an already-delivered item.
    try:
        db.owner_review(item.id, "owner-1", "owner", approved=True,
                        expected_version=item.version, approval_token=item.approval_token,
                        action_key="demo:stale")
    except WorkflowError as exc:
        print(f"stale click rejected -> {exc.code}: {exc.message}")

    item, _ = db.deliver(item.id, "manager-1", "manager", action_key="demo:deliver")
    print(f"delivered -> {item.state}")
    print("\naudit trail:")
    for ev in db.history(item.id):
        print(f"  {ev['created_at']} {ev['actor']} [{ev['actor_role']}] {ev['action']} "
              f"{ev['from_state'] or '-'} -> {ev['to_state']}")
    db.close()


if __name__ == "__main__":
    main()
