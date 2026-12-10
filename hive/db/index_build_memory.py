"""The maintenance_work_mem held by hivemind's index builds running at once, against one budget."""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from time import perf_counter


class IndexBuildMemory:
    """A ledger of the maintenance_work_mem the running index builds hold, in bytes.

    A group of builds run at once declares what it holds in total when it runs
    alone (`allow`); the budget is the largest such total, the peak finalization
    reaches anyway. A build of a later group takes its share only once the
    builds still running leave room for it, so two groups overlap without going
    past that peak.
    """

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._held = 0
        self._budget = 0

    def allow(self, total: int) -> None:
        """Raise the budget to at least `total` bytes, what a group of builds holds when it runs alone."""
        with self._changed:
            if total > self._budget:
                self._budget = total
                self._changed.notify_all()

    @contextmanager
    def hold(self, size: int) -> Iterator[float]:
        """Hold `size` bytes for the block; yield the seconds waited for them.

        Waits until the running builds leave `size` within the budget, or none is
        running: a build larger than the budget then runs alone rather than never.
        """
        start = perf_counter()
        with self._changed:
            while self._held and self._held + size > self._budget:
                self._changed.wait()
            self._held += size
        try:
            yield perf_counter() - start
        finally:
            with self._changed:
                self._held -= size
                self._changed.notify_all()
