"""PostgreSQL schema initialization and numbered SQL migration runner."""

import re
from dataclasses import dataclass
from pathlib import Path

from iris.config import log

_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_MIGRATION_FILE_RE = re.compile(r"^(\d+)_([A-Za-z0-9_]+)\.sql$")
_MIGRATION_LOCK_ID = 0x495249530001


@dataclass(frozen=True)
class Migration:
    """Represents a single versioned SQL migration file."""

    version: int
    name: str
    path: Path


def load_migrations(migrations_dir: Path | None = None) -> list[Migration]:
    """Discover and validate numbered `.sql` migration files sorted by version."""
    target_dir = migrations_dir or _MIGRATIONS_DIR
    if not target_dir.is_dir():
        raise FileNotFoundError(f"Database migrations directory not found: {target_dir}")

    migrations: list[Migration] = []
    seen_versions: dict[int, str] = {}
    for entry in sorted(target_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_file() or entry.suffix.lower() != ".sql":
            continue
        match = _MIGRATION_FILE_RE.fullmatch(entry.name)
        if not match:
            raise ValueError(
                f"Invalid migration filename {entry.name!r} in {target_dir}; expected NNN_description.sql"
            )
        version = int(match.group(1))
        if version < 1:
            raise ValueError(f"Migration version must be >= 1 in {entry.name!r}")
        if version in seen_versions:
            raise ValueError(
                f"Duplicate migration version {version}: {seen_versions[version]!r} and {entry.name!r}"
            )
        seen_versions[version] = entry.name
        migrations.append(Migration(version=version, name=entry.name, path=entry))

    if not migrations:
        raise RuntimeError(f"No SQL migration files found in {target_dir}")

    migrations.sort(key=lambda m: m.version)
    return migrations


def split_sql_statements(sql: str) -> list[str]:
    """Split a PostgreSQL script into executable statements, stripping outside-quote comments."""
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(sql)

    while i < n:
        ch = sql[i]

        # Single-line `-- ...` comment
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            newline_idx = sql.find("\n", i + 2)
            i = n if newline_idx == -1 else newline_idx + 1
            if buf and not buf[-1].isspace():
                buf.append("\n")
            continue

        # Block `/* ... */` comment (PostgreSQL supports nesting)
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if sql[i] == "/" and i + 1 < n and sql[i + 1] == "*":
                    depth += 1
                    i += 2
                elif sql[i] == "*" and i + 1 < n and sql[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth > 0:
                raise ValueError("Unterminated block comment in SQL migration")
            if buf and not buf[-1].isspace():
                buf.append(" ")
            continue

        # Single-quoted string literal (`''` escapes)
        if ch == "'":
            start = i
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            else:
                raise ValueError("Unterminated single-quoted string in SQL migration")
            buf.append(sql[start:i])
            continue

        # Double-quoted identifier (`""` escapes)
        if ch == '"':
            start = i
            i += 1
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            else:
                raise ValueError("Unterminated double-quoted identifier in SQL migration")
            buf.append(sql[start:i])
            continue

        # PostgreSQL dollar-quoted block (`$$...$$` or `$tag$...$tag$`)
        if ch == "$":
            tag_match = re.match(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$", sql[i:])
            if tag_match:
                tag = tag_match.group(0)
                end_idx = sql.find(tag, i + len(tag))
                if end_idx == -1:
                    raise ValueError(f"Unterminated dollar-quoted block {tag} in SQL migration")
                end_pos = end_idx + len(tag)
                buf.append(sql[i:end_pos])
                i = end_pos
                continue

        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf.clear()
            i += 1
            continue

        buf.append(ch)
        i += 1

    trailing = "".join(buf).strip()
    if trailing:
        statements.append(trailing)
    return statements


async def ensure_schema(conn, migrations_dir: Path | None = None) -> list[int]:
    """Apply all pending numbered SQL migrations inside per-migration transactions."""
    migrations = load_migrations(migrations_dir)
    await conn.execute("SELECT pg_advisory_lock($1)", _MIGRATION_LOCK_ID)
    try:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        rows = await conn.fetch("SELECT version, name FROM schema_migrations ORDER BY version")
        applied: dict[int, str] = {int(r["version"]): str(r["name"]) for r in rows}

        newly_applied: list[int] = []
        for mig in migrations:
            recorded_name = applied.get(mig.version)
            if recorded_name is not None:
                if recorded_name != mig.name:
                    raise RuntimeError(
                        f"Migration version {mig.version} mismatch: database recorded {recorded_name!r}, "
                        f"found {mig.name!r}"
                    )
                continue

            statements = split_sql_statements(mig.path.read_text(encoding="utf-8"))
            async with conn.transaction():
                for idx, stmt in enumerate(statements, start=1):
                    try:
                        await conn.execute(stmt)
                    except Exception as e:
                        log.error(
                            f"Migration {mig.name} failed at statement #{idx}: {type(e).__name__}: {e}",
                            exc_info=True,
                        )
                        raise
                await conn.execute(
                    "INSERT INTO schema_migrations (version, name) VALUES ($1, $2)",
                    mig.version,
                    mig.name,
                )
            log.info(f"Applied database migration {mig.name} (version {mig.version}).")
            newly_applied.append(mig.version)

        return newly_applied
    finally:
        try:
            await conn.execute("SELECT pg_advisory_unlock($1)", _MIGRATION_LOCK_ID)
        except Exception as e:
            log.warning(f"Failed to release migration advisory lock: {type(e).__name__}: {e}")
