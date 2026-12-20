"""Persistence: one protocol, two engines."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .base import Store, StoreError
from .ingest import (
    IngestError,
    IngestReport,
    IngestResult,
    ingest_directory,
    ingest_trace_file,
    iter_trace_files,
    parse_trace_file,
)
from .sqlite import SqliteStore

if TYPE_CHECKING:  # pragma: no cover
    from .postgres import PostgresStore

POSTGRES_PREFIXES = ("postgresql://", "postgres://")


def open_store(dsn: str = "./reprocase.db") -> "Store":
    """Open the store a DSN describes.

    ``postgresql://…`` selects PostgreSQL; anything else is treated as a SQLite
    file path. Local development stays a single file with no server.
    """
    if dsn.startswith(POSTGRES_PREFIXES):
        from .postgres import PostgresStore

        return PostgresStore(dsn)
    return SqliteStore(dsn)


def __getattr__(name: str):
    # Import psycopg lazily: the SDK and the SQLite path must not require it.
    if name == "PostgresStore":
        from .postgres import PostgresStore

        return PostgresStore
    raise AttributeError(name)


__all__ = [
    "IngestError",
    "IngestReport",
    "IngestResult",
    "POSTGRES_PREFIXES",
    "PostgresStore",
    "SqliteStore",
    "Store",
    "StoreError",
    "ingest_directory",
    "ingest_trace_file",
    "iter_trace_files",
    "open_store",
    "parse_trace_file",
]
