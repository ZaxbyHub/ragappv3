"""Exclusive ownership of recovery and live work for one General Chat store."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager

from .store import GeneralStore


@contextmanager
def service_owner(store: GeneralStore) -> Iterator[None]:
    """Hold an OS-backed SQLite reservation until the service finishes draining.

    The sidecar contains no user data. Its write lock is independent of all
    conversation transactions and is released by the OS after a crash. Keep
    the file in place so later workers always contend on the same object.
    """
    store.root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store.root / "service-owner.sqlite3", timeout=0)) as owner:
        try:
            owner.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            raise RuntimeError(
                "A General Chat worker already owns this data directory. Stop it before restarting."
            ) from exc
        yield
