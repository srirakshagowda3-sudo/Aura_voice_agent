from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA_PATH = Path(__file__).parent / "schema.sql"


class IntegrityError(Exception):
    """Unique / foreign-key / check violation, same for every driver."""


def _is_integrity_error(exc: Exception) -> bool:
    return any(cls.__name__ == "IntegrityError" for cls in type(exc).__mro__)


class Conn:
    def __init__(self, raw, is_pg: bool):
        self.raw = raw
        self.is_pg = is_pg

    def execute(self, sql: str, params: tuple | list = ()):
        if self.is_pg:
            sql = sql.replace("?", "%s")
        try:
            return self.raw.execute(sql, tuple(params))
        except Exception as exc:
            if _is_integrity_error(exc):
                raise IntegrityError(str(exc)) from exc
            raise

    def all(self, sql: str, params: tuple | list = ()) -> list[dict]:
        return [dict(r) for r in self.execute(sql, params).fetchall()]

    def one(self, sql: str, params: tuple | list = ()) -> dict | None:
        row = self.execute(sql, params).fetchone()
        return dict(row) if row is not None else None


class Db:
    def __init__(self, url: str | None = None):
        self.url = url or os.environ.get("DATABASE_URL", "sqlite:///aura.db")
        self.is_pg = self.url.startswith(("postgres://", "postgresql://"))
        if not self.is_pg:
            if not self.url.startswith("sqlite:///"):
                raise ValueError("DATABASE_URL must be postgresql://... or sqlite:///path")
            self.path = self.url[len("sqlite:///"):]

    def _raw(self):
        if self.is_pg:
            import psycopg
            from psycopg.rows import dict_row

            return psycopg.connect(self.url, row_factory=dict_row)
        raw = sqlite3.connect(self.path, timeout=30)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys = ON")
        raw.execute("PRAGMA journal_mode = WAL")
        return raw

    @contextmanager
    def tx(self):
        """Commit on success, roll back on any error."""
        raw = self._raw()
        try:
            yield Conn(raw, self.is_pg)
            raw.commit()
        except BaseException:
            raw.rollback()
            raise
        finally:
            raw.close()

    def init_schema(self) -> None:
        sql = SCHEMA_PATH.read_text()
        if self.is_pg:
            with self.tx() as c:
                c.raw.execute(sql)
        else:
            raw = self._raw()
            try:
                raw.executescript(sql)
            finally:
                raw.close()