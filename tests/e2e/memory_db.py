"""In-memory PostgreSQL-to-SQLite shim mimicking asyncpg connections and pools."""

import datetime
import re
import sqlite3
from contextlib import asynccontextmanager
from typing import Any, cast

from iris.db import DBManager
from iris.db.schema import ensure_schema

_DT_COLUMNS = {
    "last_active",
    "returned_at",
    "joined_at",
    "start_time",
    "end_time",
    "timestamp",
    "last_played",
    "started_at",
    "applied_at",
    "updated_at",
}
_DATE_COLUMNS = {"win_date", "date", "MAX(win_date)"}

_PLACEHOLDER_RE = re.compile(r"\$(\d+)(?:::[a-zA-Z0-9_\[\]]+)?")
_ALTER_ADD_COL_IF_NOT_EXISTS_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+([a-zA-Z_][a-zA-Z0-9_]*)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+([a-zA-Z_][a-zA-Z0-9_]*)\s+(.*)$",
    re.I | re.S,
)
_ANY_RE = re.compile(r"([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*ANY\(\$(\d+)(?:::[a-zA-Z0-9_\[\]]+)?\)")
_UNNEST_INSERT_RE = re.compile(
    r"^\s*INSERT\s+INTO\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(([^)]+)\)\s*"
    r"SELECT\s+\*\s+FROM\s+UNNEST\s*\(([^)]+)\)\s*(.*)$",
    re.I | re.S,
)
_UNNEST_DELETE_RE = re.compile(
    r"^\s*DELETE\s+FROM\s+([a-zA-Z_][a-zA-Z0-9_]*)\s+(?:AS\s+)?([a-zA-Z_][a-zA-Z0-9_]*)\s+"
    r"USING\s+UNNEST\s*\(([^)]+)\)\s+AS\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(([^)]+)\)\s+"
    r"WHERE\s+(.+?)\s+RETURNING\s+(.+)$",
    re.I | re.S,
)


def _parse_temporal(col: str, val: Any) -> Any:
    if not isinstance(val, str):
        return val
    if col in _DATE_COLUMNS:
        try:
            return datetime.date.fromisoformat(val[:10])
        except ValueError:
            return val
    if col in _DT_COLUMNS:
        try:
            return datetime.datetime.fromisoformat(val)
        except ValueError:
            return val
    return val


def _bind_param(val: Any) -> Any:
    if isinstance(val, datetime.datetime):
        return val.isoformat(sep=" ")
    if isinstance(val, datetime.date):
        return val.isoformat()
    if isinstance(val, bool):
        return 1 if val else 0
    return val


class InMemoryRecord:
    """Mimics asyncpg.Record: __iter__ yields values, keys() yields column names, [] accepts str or int."""

    def __init__(self, columns: list[str], values: tuple[Any, ...]):
        self._columns = list(columns)
        self._values = tuple(_parse_temporal(col, val) for col, val in zip(columns, values, strict=True))
        self._map = dict(zip(columns, self._values, strict=True))

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return self._map[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def keys(self):
        return self._columns

    def values(self):
        return self._values

    def items(self):
        return zip(self._columns, self._values, strict=True)

    def get(self, key: str, default: Any = None) -> Any:
        return self._map.get(key, default)


def _extract_dml_cte_statements(sql: str) -> list[str] | None:
    """Split Postgres `WITH a AS (INSERT ...), b AS (INSERT ...) SELECT 1` into sequential statements."""
    stripped = sql.strip()
    if not stripped.upper().startswith("WITH "):
        return None
    if not re.search(r"AS\s*\(\s*(?:INSERT|UPDATE|DELETE)\b", stripped, re.I):
        return None

    stmts: list[str] = []
    idx = 4
    n = len(stripped)
    while idx < n:
        as_match = re.search(r"\bAS\s*\(", stripped[idx:], re.I)
        if not as_match:
            break
        open_paren = idx + as_match.end() - 1
        depth = 0
        pos = open_paren
        in_str = False
        while pos < n:
            ch = stripped[pos]
            if ch == "'":
                if pos + 1 < n and stripped[pos + 1] == "'":
                    pos += 2
                    continue
                in_str = not in_str
            elif not in_str:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        break
            pos += 1
        stmts.append(stripped[open_paren + 1 : pos].strip())
        idx = pos + 1
        tail = stripped[idx:].lstrip()
        if not tail.startswith(","):
            break
    return stmts if stmts else None


def _translate_sql(sql: str, args: tuple[Any, ...], sqlite_conn: sqlite3.Connection) -> tuple[str | None, list[Any]]:
    """Translate PostgreSQL SQL and $N positional args to SQLite SQL + ? params."""
    s = sql.strip()

    if re.match(r"^\s*SELECT\s+pg_advisory_(?:lock|unlock)\s*\(", s, re.I):
        return None, []

    alter_match = _ALTER_ADD_COL_IF_NOT_EXISTS_RE.match(s)
    if alter_match:
        table, col, rest = alter_match.groups()
        cols = {row[1] for row in sqlite_conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col in cols:
            return None, []
        s = f"ALTER TABLE {table} ADD COLUMN {col} {rest}"

    s = re.sub(r"\bSERIAL\s+PRIMARY\s+KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", s, flags=re.I)
    s = re.sub(r"\bBIGINT\b", "INTEGER", s, flags=re.I)
    s = re.sub(r"\bGREATEST\s*\(", "MAX(", s, flags=re.I)
    s = re.sub(r"\bctid\b", "rowid", s, flags=re.I)
    s = re.sub(r"\s+INCLUDE\s*\([^)]*\)", "", s, flags=re.I)
    s = re.sub(
        r"EXTRACT\s*\(\s*DOW\s+FROM\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\)",
        r"CAST(strftime('%w', \1) AS INTEGER)",
        s,
        flags=re.I,
    )
    s = re.sub(
        r"EXTRACT\s*\(\s*HOUR\s+FROM\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\)",
        r"CAST(strftime('%H', \1) AS INTEGER)",
        s,
        flags=re.I,
    )

    extra_in_params: list[tuple[int, list[Any]]] = []

    def _replace_any(m: re.Match) -> str:
        col = m.group(1)
        p_idx = int(m.group(2)) - 1
        items = list(args[p_idx] or [])
        if not items:
            return "0 = 1"
        token = f"__ANY_PLACEHOLDER_{len(extra_in_params)}__"
        extra_in_params.append((len(extra_in_params), items))
        return f"{col} IN ({token})"

    s = _ANY_RE.sub(_replace_any, s)

    params: list[Any] = []
    out_parts: list[str] = []
    i = 0
    n = len(s)
    in_str = False
    while i < n:
        ch = s[i]
        if ch == "'":
            out_parts.append(ch)
            if i + 1 < n and s[i + 1] == "'":
                out_parts.append("'")
                i += 2
                continue
            in_str = not in_str
            i += 1
            continue
        if not in_str:
            any_tok = re.match(r"__ANY_PLACEHOLDER_(\d+)__", s[i:])
            if any_tok:
                slot = int(any_tok.group(1))
                vals = extra_in_params[slot][1]
                out_parts.append(", ".join("?" for _ in vals))
                params.extend(_bind_param(v) for v in vals)
                i += len(any_tok.group(0))
                continue
            pm = _PLACEHOLDER_RE.match(s[i:])
            if pm:
                p_idx = int(pm.group(1)) - 1
                out_parts.append("?")
                params.append(_bind_param(args[p_idx]))
                i += len(pm.group(0))
                continue
        out_parts.append(ch)
        i += 1

    return "".join(out_parts), params


class InMemoryConnection:
    """Asyncpg-compatible connection backed by an in-memory SQLite database."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self._tx_depth = 0

    def _maybe_commit(self) -> None:
        if self._tx_depth == 0:
            self._conn.commit()

    @asynccontextmanager
    async def transaction(self):
        sp = f"iris_sp_{self._tx_depth}"
        self._tx_depth += 1
        self._conn.execute(f"SAVEPOINT {sp}")
        try:
            yield
        except BaseException:
            self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            self._conn.execute(f"RELEASE SAVEPOINT {sp}")
            self._tx_depth -= 1
            if self._tx_depth == 0 and self._conn.in_transaction:
                self._conn.rollback()
            raise
        else:
            self._conn.execute(f"RELEASE SAVEPOINT {sp}")
            self._tx_depth -= 1
            self._maybe_commit()

    async def execute(self, sql: str, *args) -> str:
        unnest_match = _UNNEST_INSERT_RE.match(sql)
        if unnest_match:
            table, cols, unnest_args, suffix = unnest_match.groups()
            col_indices = [int(m.group(1)) - 1 for m in _PLACEHOLDER_RE.finditer(unnest_args)]
            col_arrays = [list(args[idx]) for idx in col_indices]
            row_count = len(col_arrays[0]) if col_arrays else 0
            if row_count == 0:
                return "INSERT 0 0"
            placeholders = ", ".join(f"${i + 1}" for i in range(len(col_arrays)))
            single_sql = f"INSERT INTO {table} ({cols}) VALUES ({placeholders}) {suffix}".strip()
            for row in zip(*col_arrays, strict=True):
                translated, params = _translate_sql(single_sql, row, self._conn)
                if translated:
                    self._conn.execute(translated, params)
            self._maybe_commit()
            return f"INSERT 0 {row_count}"

        dml_ctes = _extract_dml_cte_statements(sql)
        if dml_ctes is not None:
            for stmt in dml_ctes:
                translated, params = _translate_sql(stmt, args, self._conn)
                if translated:
                    self._conn.execute(translated, params)
            self._maybe_commit()
            return "SELECT 1"

        translated, params = _translate_sql(sql, args, self._conn)
        if translated is None:
            return "OK"
        cur = self._conn.execute(translated, params)
        self._maybe_commit()
        if translated.lstrip().upper().startswith("DELETE"):
            return f"DELETE {cur.rowcount}"
        return f"OK {cur.rowcount}"

    async def executemany(self, sql: str, records: list[tuple]) -> None:
        for rec in records:
            translated, params = _translate_sql(sql, rec, self._conn)
            if translated:
                self._conn.execute(translated, params)
        self._maybe_commit()

    async def fetch(self, sql: str, *args) -> list[InMemoryRecord]:
        unnest_del_match = _UNNEST_DELETE_RE.match(sql)
        if unnest_del_match:
            table, table_alias, unnest_args, t_alias, t_cols_raw, where_sql, returning_sql = unnest_del_match.groups()
            col_indices = [int(m.group(1)) - 1 for m in _PLACEHOLDER_RE.finditer(unnest_args)]
            col_arrays = [list(args[idx]) for idx in col_indices]
            if not col_arrays or len(col_arrays[0]) == 0:
                return []
            t_cols = [c.strip() for c in t_cols_raw.split(",")]
            clean_where = re.sub(rf"\b{re.escape(table_alias)}\.", "", where_sql)
            for idx, col_name in enumerate(t_cols, start=1):
                clean_where = re.sub(rf"\b{re.escape(t_alias)}\.{re.escape(col_name)}\b", f"${idx}", clean_where)
            clean_returning = re.sub(rf"\b{re.escape(table_alias)}\.", "", returning_sql)
            all_rows: list[InMemoryRecord] = []
            for row_vals in zip(*col_arrays, strict=True):
                single_sql = f"DELETE FROM {table} WHERE {clean_where} RETURNING {clean_returning}"
                translated, params = _translate_sql(single_sql, row_vals, self._conn)
                if translated:
                    cur = self._conn.execute(translated, params)
                    cols = [desc[0] for desc in cur.description] if cur.description else []
                    all_rows.extend(InMemoryRecord(cols, r) for r in cur.fetchall())
            self._conn.commit()
            return all_rows

        translated, params = _translate_sql(sql, args, self._conn)
        if translated is None:
            return []
        cur = self._conn.execute(translated, params)
        cols = [desc[0] for desc in cur.description] if cur.description else []
        rows = [InMemoryRecord(cols, row) for row in cur.fetchall()]
        self._maybe_commit()
        return rows

    async def fetchrow(self, sql: str, *args) -> InMemoryRecord | None:
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def fetchval(self, sql: str, *args) -> Any:
        row = await self.fetchrow(sql, *args)
        return row[0] if row else None


class InMemoryPostgresPool:
    """Asyncpg-compatible pool owning a persistent :memory: SQLite connection."""

    def __init__(self):
        self.sqlite_conn = sqlite3.connect(":memory:", check_same_thread=False)

    @asynccontextmanager
    async def acquire(self):
        yield InMemoryConnection(self.sqlite_conn)

    async def close(self) -> None:
        self.sqlite_conn.close()


async def create_in_memory_db() -> DBManager:
    """Create a real DBManager wired to an in-memory SQL database with full schema."""
    db = DBManager("postgresql://in-memory/test")
    pool = InMemoryPostgresPool()
    db.pool = cast(Any, pool)
    async with pool.acquire() as conn:
        await ensure_schema(conn)
    return db

