"""Standalone reminder scan: prints items due for a nudge.

Useful for cron jobs or testing without connecting to Discord:

    python -m bot.reminders workflow.db
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot.state import WorkflowDB


def main(argv: list[str]) -> int:
    db_path = argv[1] if len(argv) > 1 else "workflow.db"
    db = WorkflowDB(db_path)
    try:
        items = db.due_reminders()
        if not items:
            print("no reminders due")
            return 0
        for item in items:
            print(f"#{item.id} {item.state} assignee={item.assignee_id} due={item.due_at} :: {item.title}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
