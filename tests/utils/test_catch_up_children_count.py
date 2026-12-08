"""Guard the block range of a catch-up's children-count update.

update_hive_posts_children_count applies deltas for the posts created or deleted in an
inclusive block range, once, in the finalization's completion-marker transaction. The
block the previous sync completed is already counted, so a catch-up's range starts at
the block after it: otherwise each comment created in that block counts twice in every
ancestor's `children`.
"""

from typing import Any
from unittest.mock import MagicMock, patch

from hive.db.db_state import DbState


class _MarkerDb:
    """Records the statements; finds no root post with root_id = 0."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    def query_one(self, sql: str, **_: Any) -> Any:
        self.statements.append(sql)
        return 0

    def query_no_return(self, sql: str, **_: Any) -> None:
        self.statements.append(sql)

    query = query_no_return

    def close(self) -> None:
        pass


def _children_updates(massive_sync_preconditions: bool, last_completed: int, last_imported: int) -> list[str]:
    db = MagicMock()
    db.clone.return_value = _MarkerDb()
    ranged: list[str] = []
    with patch.object(
        DbState, '_execute_query_with_modified_work_mem', staticmethod(lambda db, sql, **_: ranged.append(sql))
    ):
        DbState._finalize_completion_marker(db, massive_sync_preconditions, last_completed, last_imported)
    return [sql for sql in ranged if 'update_hive_posts_children_count' in sql]


def test_a_catch_up_counts_the_children_of_the_blocks_after_the_last_completed_one() -> None:
    assert _children_updates(False, 3_010_000, 3_020_000) == [
        'SELECT hivemind_app.update_hive_posts_children_count(3010001, 3020000)'
    ]


def test_an_initial_sync_leaves_the_children_to_its_recompute() -> None:
    assert _children_updates(True, 1, 3_020_000) == []
