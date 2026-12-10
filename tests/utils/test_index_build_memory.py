"""Guard the ledger of the memory hivemind's concurrent index builds hold.

A group of builds raises the budget to what it holds alone. A build of another
group starts at once when the running builds leave room for it within the budget,
waits while they do not, and starts once enough of them end; a build larger than
the budget runs alone rather than never.
"""

import threading
from collections.abc import Callable

from hive.db.index_build_memory import IndexBuildMemory

_GB = 2**30


def _started_in_thread(memory: IndexBuildMemory, size: int) -> tuple[threading.Event, threading.Event]:
    """Start a build holding `size` on a thread; return (its start, its release)."""
    started, release = threading.Event(), threading.Event()

    def build() -> None:
        with memory.hold(size):
            started.set()
            release.wait(5)

    threading.Thread(target=build, daemon=True).start()
    return started, release


def _holding(memory: IndexBuildMemory, sizes: list[int]) -> list[Callable[[], None]]:
    """Builds holding `sizes`, started and running; return their releases."""
    releases = []
    for size in sizes:
        started, release = _started_in_thread(memory, size)
        assert started.wait(5)
        releases.append(release.set)
    return releases


def test_a_build_of_the_next_group_starts_once_the_running_builds_leave_room_for_it() -> None:
    memory = IndexBuildMemory()
    # Five builds sharing three sessions of 4 GB, as hive_votes' after the ordering.
    memory.allow(5 * 2_400 * _GB // 1000)
    votes = _holding(memory, [2_400 * _GB // 1000] * 5)
    # hive_posts' four builds sharing the same three sessions.
    memory.allow(4 * 3 * _GB)

    posts_started, posts_release = _started_in_thread(memory, 3 * _GB)
    assert not posts_started.wait(0.2), 'a build started while the running ones held the whole budget'
    votes[0]()
    assert not posts_started.wait(0.2), 'a build started where the running ones left less than its share'
    votes[1]()
    assert posts_started.wait(5), 'a build kept waiting where the running ones left room for it'
    posts_release.set()
    for release in votes[2:]:
        release()


def test_a_build_with_room_left_starts_at_once_and_reports_no_wait() -> None:
    memory = IndexBuildMemory()
    memory.allow(3 * _GB)
    releases = _holding(memory, [_GB])

    with memory.hold(_GB) as waited:
        assert waited < 0.2
    releases[0]()


def test_a_build_larger_than_the_budget_runs_once_nothing_else_holds() -> None:
    memory = IndexBuildMemory()
    memory.allow(_GB)
    releases = _holding(memory, [_GB])

    started, release = _started_in_thread(memory, 2 * _GB)
    assert not started.wait(0.2)
    releases[0]()
    assert started.wait(5), 'a build larger than the budget never started'
    release.set()
