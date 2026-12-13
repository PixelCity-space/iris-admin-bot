"""PostgreSQL schema initialization for Iris."""


async def ensure_schema(conn) -> None:
    """Create all database tables and indexes if they do not already exist."""
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS user_activity (
            user_id BIGINT,
            guild_id BIGINT,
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
        )
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS daily_stats (
            user_id BIGINT,
            guild_id BIGINT,
            channel_id BIGINT DEFAULT 0,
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
        )
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS daily_game_stats (
            user_id BIGINT,
            guild_id BIGINT,
            game_name TEXT,
            date DATE,
            minutes REAL DEFAULT 0,
            PRIMARY KEY (user_id, guild_id, game_name, date)
        )
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS role_history (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            guild_id BIGINT,
            role_name TEXT,
            action TEXT,
            timestamp TIMESTAMP
        )
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS game_activity (
            user_id BIGINT,
            guild_id BIGINT,
            role_name TEXT,
            last_played TIMESTAMP,
            total_minutes REAL DEFAULT 0,
            bot_assigned INTEGER DEFAULT 0,
            PRIMARY KEY (user_id, guild_id, role_name)
        )
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS voice_sessions (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            guild_id BIGINT,
            channel_id BIGINT,
            start_time TIMESTAMP,
            end_time TIMESTAMP,
            duration_minutes REAL,
            stream_detail TEXT,
            is_streaming BOOLEAN DEFAULT FALSE
        )
    """)
    await conn.execute("ALTER TABLE voice_sessions ADD COLUMN IF NOT EXISTS is_streaming BOOLEAN")
    await conn.execute(
        "UPDATE voice_sessions SET is_streaming = (stream_detail LIKE '%Streaming%') WHERE is_streaming IS NULL"
    )
    await conn.execute("ALTER TABLE voice_sessions ALTER COLUMN is_streaming SET DEFAULT FALSE")

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS reaction_history (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            target_user_id BIGINT,
            guild_id BIGINT,
            channel_id BIGINT,
            message_id BIGINT,
            emoji TEXT,
            timestamp TIMESTAMP
        )
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS membership_history (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            guild_id BIGINT,
            action TEXT,
            timestamp TIMESTAMP
        )
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS active_voice_sessions (
            user_id BIGINT,
            guild_id BIGINT,
            channel_id BIGINT,
            joined_at TIMESTAMP,
            multiplier REAL,
            is_streaming INTEGER DEFAULT 0,
            stream_name TEXT,
            PRIMARY KEY (user_id, guild_id)
        )
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS active_game_sessions (
            user_id BIGINT,
            guild_id BIGINT,
            game_name TEXT,
            started_at TIMESTAMP,
            PRIMARY KEY (user_id, guild_id, game_name)
        )
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS elite_history (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            guild_id BIGINT,
            category TEXT,
            win_date DATE
        )
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS voice_overlaps (
            user_id1 BIGINT,
            user_id2 BIGINT,
            guild_id BIGINT,
            date DATE,
            overlap_minutes REAL DEFAULT 0,
            PRIMARY KEY (user_id1, user_id2, guild_id, date)
        )
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS tracked_games (
            guild_id BIGINT,
            game_substring TEXT,
            role_suffix TEXT,
            PRIMARY KEY (guild_id, game_substring)
        )
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS reaction_role_messages (
            guild_id BIGINT,
            identifier TEXT,
            channel_id BIGINT,
            message_id BIGINT,
            PRIMARY KEY (guild_id, identifier)
        )
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            message_id BIGINT PRIMARY KEY,
            guild_id BIGINT,
            channel_id BIGINT,
            user_id BIGINT,
            username TEXT,
            content TEXT,
            attachments TEXT,
            timestamp TIMESTAMP,
            is_bot BOOLEAN DEFAULT FALSE
        )
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_timestamp ON messages(timestamp)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_guild ON messages(guild_id)")

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS channel_sync_state (
            guild_id BIGINT,
            channel_id BIGINT,
            oldest_message_id BIGINT,
            is_completed BOOLEAN DEFAULT FALSE,
            PRIMARY KEY (guild_id, channel_id)
        )
    """)

