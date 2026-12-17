CREATE TABLE IF NOT EXISTS guild_metadata (
    guild_id BIGINT PRIMARY KEY,
    name TEXT NOT NULL,
    icon_url TEXT,
    member_count INTEGER DEFAULT 0,
    updated_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS guild_members (
    user_id BIGINT NOT NULL,
    guild_id BIGINT NOT NULL,
    username TEXT NOT NULL,
    display_name TEXT NOT NULL,
    avatar_url TEXT,
    is_bot BOOLEAN DEFAULT FALSE,
    in_guild BOOLEAN DEFAULT TRUE,
    role_ids_json TEXT DEFAULT '[]',
    joined_at TIMESTAMP,
    updated_at TIMESTAMP NOT NULL,
    PRIMARY KEY (user_id, guild_id)
);

CREATE TABLE IF NOT EXISTS guild_channels (
    channel_id BIGINT PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    name TEXT NOT NULL,
    channel_type TEXT NOT NULL,
    parent_id BIGINT,
    category_id BIGINT,
    category_name TEXT,
    position INTEGER DEFAULT 0,
    is_deleted BOOLEAN DEFAULT FALSE,
    updated_at TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS guild_roles (
    role_id BIGINT PRIMARY KEY,
    guild_id BIGINT NOT NULL,
    name TEXT NOT NULL,
    color INTEGER DEFAULT 0,
    position INTEGER DEFAULT 0,
    is_managed BOOLEAN DEFAULT FALSE,
    is_deleted BOOLEAN DEFAULT FALSE,
    updated_at TIMESTAMP NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_guild_members_guild_present
    ON guild_members(guild_id, in_guild);

CREATE INDEX IF NOT EXISTS idx_guild_channels_guild_active
    ON guild_channels(guild_id, is_deleted, position);

CREATE INDEX IF NOT EXISTS idx_guild_roles_guild_active
    ON guild_roles(guild_id, is_deleted, position DESC);

