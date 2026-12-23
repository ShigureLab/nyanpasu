from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3


def revert_to_v6(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        DROP INDEX idx_task_context;
        DROP TRIGGER task_admitted;
        DROP TRIGGER task_transition;
        DROP TABLE task_transitions;
        DROP INDEX idx_task_session;
        DROP INDEX idx_task_merged;
        PRAGMA user_version=6;
    """)
