"""E2E and unit tests for the lightweight versioned SQL migration runner."""

import datetime
import sqlite3

import pytest

from iris.db.schema import ensure_schema, load_migrations, split_sql_statements
from tests.e2e.memory_db import InMemoryConnection, create_in_memory_db


async def test_fresh_db_applies_initial_migration_once_and_is_idempotent():
    db = await create_in_memory_db()
    assert db.pool is not None
    async with db.pool.acquire() as conn:
        applied = await conn.fetch("SELECT version, name, applied_at FROM schema_migrations ORDER BY version")
        assert [row["version"] for row in applied] == [1, 2]
        assert applied[0]["name"] == "001_initial_schema.sql"
        assert applied[1]["name"] == "002_discord_metadata.sql"
        assert all(isinstance(row["applied_at"], datetime.datetime) for row in applied)

        # Second startup run skips already-applied migrations.
        second_run = await ensure_schema(conn)
        assert second_run == []

        tables = await conn.fetch(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        table_names = {row["name"] for row in tables}
        assert {
            "user_activity", "daily_stats", "elite_runs", "messages", "schema_migrations",
            "guild_metadata", "guild_members", "guild_channels", "guild_roles",
        } <= table_names
    await db.close()


async def test_live_2026_12_13_schema_upgrades_preserving_data_and_swapping_indexes():
    """Simulate the 2026-12-13 13:19 (3ac0929) production DB without elite_runs and with old indexes."""
    raw = sqlite3.connect(":memory:", check_same_thread=False)
    raw.executescript("""
        CREATE TABLE user_activity (
            user_id INTEGER,
            guild_id INTEGER,
            last_active TIMESTAMP,
            returned_at TIMESTAMP DEFAULT NULL,
            message_count INTEGER DEFAULT 0,
            reaction_count INTEGER DEFAULT 0,
            voice_minutes REAL DEFAULT 0,
            qualified_voice_minutes REAL DEFAULT 0,
            points_total REAL DEFAULT 0,
            stream_minutes REAL DEFAULT 0,
            joined_at TIMESTAMP,
            media_count INTEGER DEFAULT 0,
            spotify_minutes REAL DEFAULT 0,
            PRIMARY KEY (user_id, guild_id)
        );
        CREATE TABLE daily_stats (
            user_id INTEGER,
            guild_id INTEGER,
            channel_id INTEGER DEFAULT 0,
            date DATE,
            messages INTEGER DEFAULT 0,
            reactions INTEGER DEFAULT 0,
            voice_minutes REAL DEFAULT 0,
            points REAL DEFAULT 0,
            stream_minutes REAL DEFAULT 0,
            game_minutes REAL DEFAULT 0,
            media_count INTEGER DEFAULT 0,
            spotify_minutes REAL DEFAULT 0,
            PRIMARY KEY (user_id, guild_id, channel_id, date)
        );
        CREATE TABLE daily_game_stats (
            user_id INTEGER,
            guild_id INTEGER,
            game_name TEXT,
            date DATE,
            minutes REAL DEFAULT 0,
            PRIMARY KEY (user_id, guild_id, game_name, date)
        );
        CREATE TABLE voice_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            guild_id INTEGER,
            channel_id INTEGER,
            start_time TIMESTAMP,
            end_time TIMESTAMP,
            duration_minutes REAL,
            stream_detail TEXT,
            is_streaming BOOLEAN DEFAULT FALSE
        );
        CREATE TABLE active_voice_sessions (
            user_id INTEGER,
            guild_id INTEGER,
            channel_id INTEGER,
            joined_at TIMESTAMP,
            multiplier REAL,
            is_streaming INTEGER DEFAULT 0,
            stream_name TEXT,
            is_qualified INTEGER DEFAULT 0,
            PRIMARY KEY (user_id, guild_id)
        );
        CREATE INDEX idx_daily_stats_guild_date_cov ON daily_stats(guild_id, date);
        CREATE INDEX idx_daily_stats_user_guild_date_cov ON daily_stats(user_id, guild_id, date);
        CREATE INDEX idx_daily_game_stats_guild_date ON daily_game_stats(guild_id, date);
        CREATE INDEX idx_daily_game_stats_user_guild_date ON daily_game_stats(user_id, guild_id, date);

        INSERT INTO user_activity (user_id, guild_id, message_count, points_total)
        VALUES (101, 999, 42, 123.5);
    """)
    conn = InMemoryConnection(raw)

    applied_first = await ensure_schema(conn)
    assert applied_first == [1, 2]

    # Pre-existing live row survived intact, new table exists, indexes were upgraded.
    user_row = await conn.fetchrow(
        "SELECT message_count, points_total FROM user_activity WHERE user_id = $1 AND guild_id = $2",
        101,
        999,
    )
    assert user_row is not None
    assert user_row["message_count"] == 42
    assert user_row["points_total"] == pytest.approx(123.5)

    tables = {r["name"] for r in await conn.fetch("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"elite_runs", "guild_metadata", "guild_members", "guild_channels", "guild_roles"} <= tables

    indexes = {r["name"] for r in await conn.fetch("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_daily_stats_guild_date_cov2" in indexes
    assert "idx_daily_stats_guild_channel_msg" in indexes
    assert "idx_daily_stats_user_guild_date_cov2" in indexes
    assert "idx_daily_stats_guild_date_cov" not in indexes
    assert "idx_daily_game_stats_guild_date" not in indexes

    # Next restart skips 001.
    assert await ensure_schema(conn) == []
    raw.close()


async def test_incremental_migrations_run_in_numeric_order_and_rollback_on_failure(tmp_path):
    raw = sqlite3.connect(":memory:", check_same_thread=False)
    conn = InMemoryConnection(raw)

    (tmp_path / "001_init.sql").write_text(
        "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL);\n",
        encoding="utf-8",
    )
    (tmp_path / "2_add_flag.sql").write_text(
        "ALTER TABLE items ADD COLUMN IF NOT EXISTS active INTEGER DEFAULT 1;\n"
        "INSERT INTO items (id, name, active) VALUES (1, 'seed;one', 1);\n",
        encoding="utf-8",
    )
    (tmp_path / "10_update_flag.sql").write_text(
        "UPDATE items SET active = 2 WHERE id = 1;\n",
        encoding="utf-8",
    )

    applied = await ensure_schema(conn, migrations_dir=tmp_path)
    assert applied == [1, 2, 10]
    row = await conn.fetchrow("SELECT name, active FROM items WHERE id = $1", 1)
    assert row is not None and row["name"] == "seed;one" and row["active"] == 2

    # Failing migration #11 rolls back partial DDL/DML and is not recorded.
    bad_file = tmp_path / "011_broken.sql"
    bad_file.write_text(
        "CREATE TABLE should_rollback (id INTEGER PRIMARY KEY);\n"
        "THIS IS NOT VALID SQL SYNTAX;\n",
        encoding="utf-8",
    )
    with pytest.raises(sqlite3.OperationalError):
        await ensure_schema(conn, migrations_dir=tmp_path)

    tables = {r["name"] for r in await conn.fetch("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "should_rollback" not in tables
    versions = [r["version"] for r in await conn.fetch("SELECT version FROM schema_migrations ORDER BY version")]
    assert versions == [1, 2, 10]

    # Fixing #11 and re-running applies only #11.
    bad_file.write_text("CREATE TABLE should_exist (id INTEGER PRIMARY KEY);\n", encoding="utf-8")
    assert await ensure_schema(conn, migrations_dir=tmp_path) == [11]
    tables_after = {r["name"] for r in await conn.fetch("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "should_exist" in tables_after
    raw.close()


async def test_advisory_lock_always_released_and_mismatch_or_bad_files_fail_fast(tmp_path):
    (tmp_path / "bad_name.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid migration filename"):
        load_migrations(tmp_path)
    (tmp_path / "bad_name.sql").unlink()

    (tmp_path / "002_a.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "002_b.sql").write_text("SELECT 2;", encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate migration version 2"):
        load_migrations(tmp_path)
    (tmp_path / "002_b.sql").unlink()

    # Track exact advisory lock/unlock calls around failure and success.
    raw = sqlite3.connect(":memory:", check_same_thread=False)
    base_conn = InMemoryConnection(raw)
    executed: list[str] = []

    class _SpyConn:
        def transaction(self):
            return base_conn.transaction()

        async def fetch(self, sql: str, *args):
            return await base_conn.fetch(sql, *args)

        async def execute(self, sql: str, *args):
            executed.append(sql)
            return await base_conn.execute(sql, *args)

    spy = _SpyConn()
    await ensure_schema(spy, migrations_dir=tmp_path)
    assert any("pg_advisory_lock" in s for s in executed)
    assert any("pg_advisory_unlock" in s for s in executed)

    # Renaming an already-applied version file must fail fast.
    (tmp_path / "002_a.sql").rename(tmp_path / "002_renamed.sql")
    executed.clear()
    with pytest.raises(RuntimeError, match="Migration version 2 mismatch"):
        await ensure_schema(spy, migrations_dir=tmp_path)
    assert any("pg_advisory_unlock" in s for s in executed)
    raw.close()


def test_sql_statement_splitter_handles_comments_quotes_and_dollar_blocks():
    script = """
    -- Leading comment; ignored
    CREATE TABLE /* nested /* comment; */ */ demo (
        id INTEGER PRIMARY KEY,
        label TEXT DEFAULT 'a;b''c'
    );
    DO $$
    BEGIN
        PERFORM 1;
        RAISE NOTICE 'semi;colon';
    END
    $$;
    /* trailing comment */
    """
    stmts = split_sql_statements(script)
    assert len(stmts) == 2
    assert stmts[0].startswith("CREATE TABLE")
    assert "'a;b''c'" in stmts[0]
    assert stmts[1].startswith("DO $$") and stmts[1].endswith("$$")

