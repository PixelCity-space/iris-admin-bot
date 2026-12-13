# Iris Configuration Guide

All instance-specific runtime configuration lives in `config/*.json` (ignored by Git so server IDs, custom emojis, and bot-synced role IDs stay local).  
Tracked `*.example.json` templates sit right next to them as clean starting points.

---

## 5-Minute Quickstart

1. **Initialize local files** from the templates (never overwrites existing files):
   ```bash
   python main.py --init
   ```
2. **Edit `.env`** with your bot token and PostgreSQL connection string (`DISCORD_TOKEN`, `DATABASE_URL`).
3. **Edit `config/bot.json`** and set at minimum:
   - `channels.guild_id` — your Discord server ID.
   - Either `roles.stage_1_id`, `roles.stage_2_id`, `roles.basic_member_role_id`, **or** keep `roles.role_sync` enabled with `0` IDs so the bot auto-creates and saves those roles on first startup.
4. **Validate everything before starting the bot**:
   ```bash
   python main.py --check
   ```
5. **Run the bot**:
   ```bash
   python main.py
   ```

> **Tip (VS Code / Cursor):** `.vscode/settings.json` wires `config/schemas/*.schema.json` automatically for hover docs, enum autocomplete, and typo checking.

---

## File Reference

| File | Purpose | Auto-updated by bot? |
| :--- | :--- | :--- |
| `bot.json` | Guild/admin/AFK/excluded channels, inactivity & basic roles (or `role_sync`), UI/locale defaults, `default_games`, `media.patterns`, `user_mapping`. | Yes (`roles.stage_1_id`, `stage_2_id`, `basic_member_role_id` when `role_sync` resolves/creates them) |
| `activity.json` | Points weights, anti-spam windows, inactivity day counts, elite & basic-member thresholds. | No |
| `elites.json` | Weekly Spotlight roles (`spotify`, `godgamer`, `variety`, `streamer`, `media`, `hall_of_fame`), `previous_names`, `retired_names`. | Yes (`role_id` when roles are resolved/created) |
| `emojis.json` | Custom Discord emoji overrides (`<:name:id>`) for `Icons`. Falls back to Unicode defaults if omitted/empty. | No |
| `logging.json` | Audit embed forwarding channels, per-event toggles, `db_telemetry` slow-query thresholds, and PostgreSQL message archive/backfill rules. | No |
| `notifications.json` | Shared card layout (`notification_defaults`) + `welcome`, `leave`, and `boost` messages/cards. | No |
| `reaction_roles.json` | Persistent button (`buttons`) and reaction (`reactions`) role menu panels. | No (panel message IDs live in DB `reaction_role_messages`) |
| `locales/*.json` | **Tracked in Git.** Symmetric `en.json` and `hu.json` UI strings (must keep exact key parity across locales). | No |

---

## Key Details by File

### 1. `bot.json`
- **`channels`**:
  - `guild_id` *(int, required > 0)*: Target guild ID.
  - `admin_id` *(int)*: Restricts `!sync_iris` / `!clear_commands_iris` to one channel (`0` = allow anywhere).
  - `afk_id` *(int)*: Extra AFK voice channel ID (in addition to Discord's built-in `guild.afk_channel`).
  - `excluded` *(int[])*: Text channels ignored by message/reaction scoring.
- **`roles`**:
  - `stage_1_id`, `stage_2_id`, `basic_member_role_id`: Target system role IDs. May be `0` if `role_sync.<key>` is configured.
  - `elite_exclude_role_id`: Members holding this role cannot win weekly Elites (usually `stage_1_id`).
  - `basic_member_excluded_roles` *(int[])*: Exempt roles (e.g. bots/guests/mods) that won't receive Basic Member.
  - `role_sync`: `{ "stage_1": {"enabled": true, "name": "...", "color": "0x..."}, ... }`. Keeps existing roles synced in place (never deletes them).
- **`ui`**:
  - `language`: `"en"` or `"hu"` (must match `config/locales/<language>.json`).
  - `default_games`: Case-insensitive activity substring -> Discord role suffix (e.g. `"World of Warcraft": "WoW"`).
  - `game_role_prefix`: When `""`, **only** games matched by `default_games` get auto-roles; when non-empty (e.g. `"Player: "`), all played games get `<prefix><game>` roles.
  - `presence_rotation`: Ordered rotation list using `"stats"`, `"elites"`, `"games"`, `"sassy"`.
- **`media.patterns`**: Regexes matching media URLs (`youtube`, `imgur`, `.png`, `.mp4`, etc.).
- **`user_mapping`**: Single-hop alt-to-main dictionary (`{"<alt_id>": <main_id>}`). Self-links (`A -> A`) and chains (`A -> B -> C`) fail `Config.validate()`.

### 2. `activity.json`
- **`thresholds`**:
  - `stage_1_days` / `stage_2_grace_days`: Inactivity days before `Stage 1`, and grace days after returning (`Stage 2`).
  - `inactive_game_days`: Days of not playing before bot-assigned game roles are cleaned up.
  - `basic_member_time_threshold_minutes`: Qualified peer voice minutes needed for `Basic Member` (`0` disables).
  - `elites_win_threshold`: Total weekly Elite wins required for `hall_of_fame` (`Icon` / `GOAT`).
  - `variety_min_minutes`: Weekly minutes per game required for it to count toward `variety`.
- **`scoring`**:
  - `points_message_scale` must be `> 0`. Length bonus = `min(len(effective_text) / scale, max)`.
  - `points_voice_per_min` applies to unmuted voice with at least one other human (`main_id`) in channel (`1 pt/min` if muted, `0` if deafened/solo/AFK).

### 3. `elites.json`
Each category key (`spotify`, `godgamer`, `variety`, `streamer`, `media`, `hall_of_fame`) supports:
- `role_id`: Discord role ID (`0` to auto-find by name or auto-create, adopting via DB `elite_role_state` on renames).
- `name`, `color` (`"0xRRGGBB"` or `"#RRGGBB"`), `enabled` (`true`/`false`), `previous_names` (`string[]`).
- Top-level `retired_names` (`string[]`): Legacy role names to delete cleanly (never deletes protected system/reaction roles).

### 4. `logging.json`
- `global_channel_id`: Fallback audit log channel when an event's own `channel_id` is `null`.
- `db_telemetry`: Logs `WARNING` when queries exceed `slow_query_ms` or pool acquires exceed `slow_acquire_ms`.
- `archive.retention_days`: `0` keeps archived messages forever; `> 0` prunes messages older than N days every 24h.
- `archive.historical_sync`: Backfills channel message history in reverse (`batch_size` max `100` per `delay_seconds`).

### 5. `notifications.json`
Defaults in `notification_defaults` apply to `welcome`, `leave`, and `boost` unless overridden.
- `mode`: `"image"` (renders PNG card with Pillow) or `"embed"`.
- `images`: List of hex colors (`"0c0d10"`), HTTP URLs, or workspace-relative asset paths (`"assets/images/boost_bg.png"`). Chosen randomly per event.
- **Supported Placeholders**:
  - `{user.mention}`, `{user.name}`, `{user.avatar}` (icon/thumbnail only)
  - `{guild.name}`, `{guild.icon}` (icon/thumbnail only)
  - `{member_count}`, `{boost_count}`, `{boost_tier}`

### 6. `reaction_roles.json`
Array of panel objects:
- `identifier` *(required, unique non-empty string)*: Persisted DB key (`reaction_role_messages`). Do not change after posting unless migrating intentionally.
- `mode`: `"buttons"` (Components V2 `ActionRow` buttons) or `"reactions"` (emoji reactions).
- `mappings`: Each item takes `role_id` (`0` + `role_name` to auto-resolve by name), `emoji` or `emoji_name`, `label`, and button `style` (`primary`, `secondary`, `success`, `danger`, `blurple`, `grey`, `gray`, `green`, `red`).

---

## Common Pitfalls

- **Bot Role Hierarchy**: Move the bot's own Discord role **above** all managed roles (`Stage 1`, `Stage 2`, `Basic Member`, `Elites`, `Reaction Roles`, and `Game Roles`). Discord blocks role edits at or above the bot's highest role.
- **Privileged Gateway Intents**: Enable **Presence**, **Server Members**, and **Message Content** intents in the Discord Developer Portal (game/Spotify tracking, member join/leave, and message length scoring depend on them).
- **Custom Emoji Format**: Guild emojis in `emojis.json` or `reaction_roles.json` must use `<:name:123456789012345678>` (or `<a:name:id>` for animated), or resolve dynamically via `emoji_name` in `reaction_roles.json`.
- **Docker / Alternate Config Path**: Set `IRIS_CONFIG_DIR=/path/to/config` to load JSON configs from outside the default `config/` folder.

