"""Guardrails enforced by SQLite itself, not by prompt wording.

* The connection is opened read-only (``mode=ro``) and with ``query_only``.
* An authorizer callback approves every operation SQLite is about to perform:
  only SELECT, reads and an allow-list of functions pass. DROP, UPDATE, ATTACH,
  PRAGMA, writes and unknown functions are denied before they run.
* Internal tables (approval queue) cannot be read at all.
* PII columns come back as NULL for roles that may not see them (SQLITE_IGNORE).
* A progress handler aborts queries that run longer than the time budget,
  and results are capped at ``max_rows``.
"""
from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from .db import INTERNAL_TABLES, PII_COLUMNS

ALLOWED_FUNCTIONS = frozenset({
    "count", "sum", "avg", "min", "max", "total", "round", "abs", "coalesce", "ifnull", "nullif",
    "lower", "upper", "length", "substr", "substring", "trim", "ltrim", "rtrim", "replace", "instr",
    "printf", "format", "date", "time", "datetime", "julianday", "strftime", "unixepoch",
    "group_concat", "string_agg", "iif", "cast", "like", "glob", "row_number", "rank", "dense_rank",
    "lag", "lead", "first_value", "last_value", "ntile", "percent_rank", "cume_dist",
})
_ALLOWED_ACTIONS = {
    getattr(sqlite3, "SQLITE_SELECT", 21),
    getattr(sqlite3, "SQLITE_READ", 20),
    getattr(sqlite3, "SQLITE_FUNCTION", 31),
    getattr(sqlite3, "SQLITE_RECURSIVE", 33),
}
_READ = getattr(sqlite3, "SQLITE_READ", 20)
_FUNCTION = getattr(sqlite3, "SQLITE_FUNCTION", 31)


class QueryRejected(Exception):
    """The query was refused by a guardrail. The message is safe to show the model."""


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[list]
    truncated: bool
    ms: int


class SafeReader:
    def __init__(self, db_path: str | Path, *, see_pii: bool, max_rows: int = 200, time_budget_s: float = 2.0):
        self.db_path, self.see_pii = Path(db_path), see_pii
        self.max_rows, self.time_budget_s = max_rows, time_budget_s

    def _authorize(self, action, arg1, arg2, _db, _trigger):
        if action not in _ALLOWED_ACTIONS:
            return sqlite3.SQLITE_DENY
        if action == _READ:
            table = (arg1 or "").lower()
            if table in INTERNAL_TABLES:
                return sqlite3.SQLITE_DENY
            if not self.see_pii and (table, (arg2 or "").lower()) in PII_COLUMNS:
                return sqlite3.SQLITE_IGNORE  # column reads as NULL
        if action == _FUNCTION and (arg2 or "").lower() not in ALLOWED_FUNCTIONS:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(f"{self.db_path.resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
        con.execute("PRAGMA query_only = ON")
        con.set_authorizer(self._authorize)
        return con

    def query(self, sql: str, params: tuple | dict = ()) -> QueryResult:
        sql = sql.strip().rstrip(";").strip()
        if not sql:
            raise QueryRejected("Empty query.")
        if not re.match(r"(?is)^\s*(select|with)\b", sql):
            raise QueryRejected("Only SELECT queries are allowed (read-only access).")
        con = self._connect()
        deadline = time.monotonic() + self.time_budget_s
        con.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 2000)
        started = time.monotonic()
        try:
            cur = con.execute(sql, params)
            rows = cur.fetchmany(self.max_rows + 1)
            columns = [d[0] for d in cur.description or ()]
        except sqlite3.DatabaseError as e:
            msg = str(e)
            if "interrupted" in msg:
                raise QueryRejected(f"Query stopped: it ran longer than {self.time_budget_s:g}s.") from None
            if "not authorized" in msg or "prohibited" in msg:
                raise QueryRejected("Blocked by the read-only policy (writes, schema changes, "
                                    "PRAGMA, ATTACH and internal tables are not allowed).") from None
            if "one statement" in msg:
                raise QueryRejected("Only one statement per call.") from None
            raise QueryRejected(f"SQL error: {msg}") from None
        finally:
            con.close()
        truncated = len(rows) > self.max_rows
        return QueryResult(columns, [list(r) for r in rows[: self.max_rows]], truncated,
                           int((time.monotonic() - started) * 1000))


def mask_email(email: str) -> str:
    user, _, domain = email.partition("@")
    return f"{user[:1]}***@{domain}" if domain else "***"


def mask_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone)
    return f"***-***-{digits[-4:]}" if len(digits) >= 4 else "***"
