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
            is_qualified INTEGER DEFAULT 0,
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
        CREATE TABLE IF NOT EXISTS elite_role_state (
            guild_id BIGINT,
            category_key TEXT,
            role_id BIGINT,
            PRIMARY KEY (guild_id, category_key)
        )
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS elite_runs (
            guild_id BIGINT PRIMARY KEY,
            last_run_date DATE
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

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS channel_sync_state (
            guild_id BIGINT,
            channel_id BIGINT,
            oldest_message_id BIGINT,
            is_completed BOOLEAN DEFAULT FALSE,
            PRIMARY KEY (guild_id, channel_id)
        )
    """)

    # Performance indexes covering guild-scoped analytics, leaderboards, exports, and inactivity checks.
    await conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_user_activity_guild_points_cov
        ON user_activity(guild_id, points_total DESC)
        INCLUDE (user_id)
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_user_activity_guild_last_active ON user_activity(guild_id, last_active)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_user_activity_returned ON user_activity(guild_id) WHERE returned_at IS NOT NULL")
    await conn.execute("DROP INDEX IF EXISTS idx_daily_stats_guild_date_cov")
    await conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_daily_stats_guild_date_cov2
        ON daily_stats(guild_id, date)
        INCLUDE (user_id, channel_id, points, messages, reactions, voice_minutes, stream_minutes, media_count, spotify_minutes)
    """)
    await conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_daily_stats_guild_channel_msg
        ON daily_stats(guild_id, channel_id)
        INCLUDE (messages)
        WHERE channel_id <> 0
    """)
    await conn.execute("DROP INDEX IF EXISTS idx_daily_stats_user_guild_date_cov")
    await conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_daily_stats_user_guild_date_cov2
        ON daily_stats(user_id, guild_id, date)
        INCLUDE (channel_id, messages, reactions, points, voice_minutes, stream_minutes, game_minutes, media_count, spotify_minutes)
    """)
    await conn.execute("DROP INDEX IF EXISTS idx_daily_game_stats_guild_date")
    await conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_daily_game_stats_guild_date_cov
        ON daily_game_stats(guild_id, date)
        INCLUDE (user_id, game_name, minutes)
    """)
    await conn.execute("DROP INDEX IF EXISTS idx_daily_game_stats_user_guild_date")
    await conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_daily_game_stats_user_guild_date_cov
        ON daily_game_stats(user_id, guild_id, date)
        INCLUDE (game_name, minutes)
    """)
    await conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_voice_sessions_guild_start_cov
        ON voice_sessions(guild_id, start_time)
        INCLUDE (channel_id, duration_minutes, user_id)
    """)
    await conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_voice_sessions_guild_user_cov
        ON voice_sessions(guild_id, user_id)
        INCLUDE (duration_minutes)
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_voice_sessions_guild_streaming ON voice_sessions(guild_id, start_time DESC) WHERE is_streaming = TRUE")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_voice_overlaps_user_guild_date ON voice_overlaps(user_id1, guild_id, date)")
    await conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_reaction_history_user_guild_ts_cov
        ON reaction_history(user_id, guild_id, timestamp)
        INCLUDE (emoji, target_user_id)
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_membership_history_guild_ts ON membership_history(guild_id, timestamp DESC)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_role_history_guild_ts ON role_history(guild_id, timestamp DESC)")
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_elite_history_guild_date ON elite_history(guild_id, win_date DESC)")
    await conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_elite_history_guild_user
        ON elite_history(guild_id, user_id)
        INCLUDE (category)
    """)
    await conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_game_activity_guild_role_cov
        ON game_activity(guild_id, role_name)
        INCLUDE (user_id, total_minutes, last_played)
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_game_activity_inactive ON game_activity(guild_id, last_played) WHERE bot_assigned = 1")
    await conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_messages_guild_ts_cov
        ON messages(guild_id, timestamp)
        INCLUDE (channel_id)
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_guild_channel_ts ON messages(guild_id, channel_id, timestamp)")

