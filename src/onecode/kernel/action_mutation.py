"""Revocable commit rights for PathGuard mutations in bounded actions.

This is cooperative protection for managed writes, not cancellation of Python
threads, arbitrary filesystem calls, subprocesses, or external side effects.
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import RLock


class ActionMutationRevoked(RuntimeError):
    pass


_active_scope: ContextVar["ActionMutationScope | None"] = ContextVar("action_mutation_scope", default=None)


class ActionMutationScope:
    def __init__(self) -> None:
        self._lock = RLock()
        self._revoked = False
        self._temporaries: set[tuple[int, str]] = set()

    @contextmanager
    def activate(self) -> Iterator[None]:
        token = _active_scope.set(self)
        try:
            yield
        finally:
            self.revoke()
            _active_scope.reset(token)

    @contextmanager
    def commit(self) -> Iterator[None]:
        # Only filesystem publication/registration belongs in this section.
        # In particular, writing and fsync must not hold the revocation lock.
        with self._lock:
            if self._revoked:
                raise ActionMutationRevoked("bounded action no longer has mutation rights")
            yield

    def track_temporary(self, directory_fd: int, name: str) -> None:
        # Caller pins the directory until forgetting the file, and creates and
        # registers it in one commit section. No path is re-resolved on revoke.
        with self._lock:
            self._temporaries.add((directory_fd, name))

    def forget_temporary(self, directory_fd: int, name: str) -> None:
        with self._lock:
            self._temporaries.discard((directory_fd, name))

    def revoke(self) -> None:
        # A commit that already entered the lock finishes before timeout is
        # reported. No later commit can start, even if the old worker resumes.
        with self._lock:
            self._revoked = True
            for directory_fd, name in self._temporaries:
                try:
                    os.unlink(name, dir_fd=directory_fd)
                except OSError:
                    # The worker's finally block retries cleanup; an open
                    # staged file cannot be unlinked on every platform.
                    pass
            self._temporaries.clear()


def current_mutation_scope() -> ActionMutationScope | None:
    return _active_scope.get()
