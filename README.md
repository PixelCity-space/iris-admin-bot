# Iris

A high-signal Discord community analytics, engagement, and server automation bot built with `discord.py`, `asyncpg`, Pillow, and Matplotlib.

Iris tracks real server activity without cluttering channels. Leaderboards, member profiles, charts, Elite standings, and structured server diagnostics live behind ephemeral Discord Components V2 cards, while role lifecycles, game tracking, welcome cards, and PostgreSQL audit archiving run quietly in the background.

---

## Core Capabilities

- **Multi-Dimensional Activity Engine**: Scores messages, media attachments and embeds, reactions, voice participation tiers (active voice, muted, deafened, streaming, camera), Spotify listening, and bidirectional voice overlaps (`voice_overlaps`).
- **Unified Alt-to-Main Identity**: Maps secondary Discord accounts to a single main identity in `config/bot.json`, merging points, playtime, inactivity timers, ranks, and game roles cleanly.
- **Silent Weekly Elites & GOAT Progression**: Every Monday, `ElitesCog` computes top performers across five categories (`spotify`, `gamer_total`, `gamer_variety`, `streamer`, `media`), rotates weekly Elite roles, and promotes multi-time winners to the Hall of Fame role with zero channel spam.
- **Automated Role Pipelines**:
  - Tracked game-presence role assignment and automatic cleanup after configurable inactivity (`default_games`).
  - Stage 1 / Stage 2 inactivity and return-grace role transitions (`InactivityService`).
  - Basic Member role awards once qualified voice minutes pass the configured threshold.
  - Persistent reaction and button role panels (`config/reaction_roles.json`).
- **Custom Welcome, Leave & Boost Cards**: Renders 1100x500 PNG member cards in memory with Pillow (rounded avatars, dynamic ring colors, auto-fitted Roboto typography, local or remote backgrounds), with embed and plain-text fallback support.
- **Audit Forwarding & PostgreSQL Archive**: Logs deletes (with archive fallback for uncached messages), edits, member events, bans/unbans, role/channel/emoji mutations, voice switches, and slash command usage, backed by throttled historical backfill and configurable retention pruning.
- **Ephemeral Analytics & One-Click JSON Export**: Interactive Components V2 views (`/top`, `/me`, `/elites`), off-loop Matplotlib visualizations (`/server-analysis`), and an owner-only single-file JSON snapshot exporter (`/export`).

---

## Commands

All user-facing slash commands respond ephemerally to keep channels clean. Owner commands require both Discord Administrator permissions and a live bot/guild owner check.

### Public Commands

| Command | Description |
| :--- | :--- |
| `/top [timeframe]` | Interactive ephemeral Top 10 leaderboard (`weekly`, `monthly`, `alltime`) with tab buttons and quick jump to `/me`. |
| `/me` | Personal profile card showing rank, weighted points, voice/Spotify stats, favorite emoji/channel, voice partner, top games, and a 7-day activity chart. |
| `/elites` | Two-tab Components V2 card displaying live weekly category leaders, personal progress, and the sorted Top 10 GOAT Hall of Fame leaderboard. |
| `/server-analysis <type> <timeframe>` | Renders peak activity heatmaps (7x24), voice usage bars, average session duration bars, or top text channel charts. |

### Owner Commands

| Command | Description |
| :--- | :--- |
| `/export [section] [days]` | Exports structured server diagnostics (`all`, `server`, `members`, `games`, `logs`) as an attached JSON file with an inline summary embed. |
| `/sync [mode]` | Synchronizes the application command tree (`guild`, `copy`, `global`). |
| `!sync_iris [mode]` | Prefix fallback for tree sync (restricted to the configured admin channel). |
| `!clear_commands_iris` | Clears global and guild slash commands from Discord (restricted to the configured admin channel). |

---

## Architecture

Iris separates Discord gateway adapters, async business services, rendering pipelines, and PostgreSQL repositories into distinct layers:

```text
iris-v1/
|-- main.py                          # Entry point
|-- pyproject.toml                   # Package metadata, dependencies, Ruff & Pytest config
|-- config/                          # Modular domain configs and i18n locales
|   |-- bot.json                     # Channels, roles, UI defaults, tracked games, alt mappings
|   |-- activity.json                # Scoring weights and inactivity/elite thresholds
|   |-- elites.json                  # Elite category role IDs, names, and colors
|   |-- emojis.json                  # Custom Discord emoji overrides mapped by Icons
|   |-- logging.json                 # Audit channels, event toggles, archive & sync policy
|   |-- notifications.json           # Welcome, leave, and boost card/embed templates
|   |-- reaction_roles.json          # Button and reaction role panel definitions
|   `-- locales/                     # Symmetric hu.json and en.json translations
|-- assets/
|   |-- fonts/                       # Bundled Roboto Regular & Bold TTF fonts
|   `-- images/                      # Local notification card backgrounds (boost_bg.png)
`-- iris/
    |-- bot.py                       # IrisBot lifecycle, cog loader, HTTP session, global error hook
    |-- config/                      # Settings loader, rotating file logger, i18n registry
    |-- db/                          # asyncpg pool manager, schema/indexes, domain repositories
    |-- discord/cogs/                # Thin cogs: admin, analytics, archive, boost, elites, events, export, logging, presence, reaction_roles, stats
    |-- services/                    # Pure domain logic: activity, analytics, exporter, game_tracker, inactivity, notifications, stats, voice_tracker
    |-- rendering/                   # In-memory Pillow card composer & OO Matplotlib chart generator
    |-- ui/                          # Emoji registry & Components V2 LayoutViews
    `-- utils/                       # UTC normalization, hex color parsing, and in-memory attachments
```

---

## Setup & Deployment

### Prerequisites

- Python **3.11+**
- **PostgreSQL** instance
- Discord Bot Application with all three **Privileged Gateway Intents** enabled in the Discord Developer Portal:
  - **Presence Intent**
  - **Server Members Intent**
  - **Message Content Intent**

### Installation

```bash
git clone https://github.com/PixelCity-space/IRIS-admin-discord-bot-v1.git
cd IRIS-admin-discord-bot-v1
pip install -e .
```

### Environment Variables

Create a `.env` file in the project root (see `.env.example`):

```env
DISCORD_TOKEN=your_discord_bot_token_here
DATABASE_URL=postgresql://user:password@localhost:5432/iris
```

### Configuration

Instance configs live inside `config/*.json` (gitignored) with clean tracked templates in `config/*.example.json`. Bootstrap and validate them before running the bot:

```bash
python main.py --init    # Copies .env.example -> .env and config/*.example.json -> config/*.json (never overwrites)
python main.py --check   # Validates config types, regexes, locales, emojis, and required IDs
```

- See **[config/README.md](config/README.md)** for a 5-minute quickstart, full field reference, and placeholder cheatsheet:
  - `config/bot.json`: guild/admin/AFK/excluded channels, Stage 1/2 & Basic Member roles (`role_sync`), `user_mapping`, `ui.default_games`.
  - `config/activity.json`: message/reaction/voice/stream/media scoring multipliers and day/minute thresholds.
  - `config/elites.json`: role IDs, names, colors, and retirement rules for Weekly Spotlight and Hall of Fame.
  - `config/notifications.json`: shared `notification_defaults` plus `welcome`, `leave`, and `boost` card layouts.
  - `config/logging.json`: global/per-event log channels, DB slow-query telemetry, and archive retention/backfill cadence.
  - `config/reaction_roles.json`: reaction and button role panels.
  - `config/emojis.json`: optional custom emoji strings overriding Unicode defaults.

### Running

```bash
python main.py
```

Tables and PostgreSQL performance indexes are created automatically on startup. Once the bot is online, run `!sync_iris guild` in the configured admin channel to register slash commands on your server.

### Running with Docker Compose

1. Create `.env` and initialize local `config/*.json` templates (without Python installed locally, you can run `--init` through Compose):

```bash
cp .env.example .env
docker compose run --rm --no-deps iris python main.py --init
```

2. Set `DISCORD_TOKEN` in `.env` and fill in your server/channel/role IDs in `config/*.json`.
3. Validate configuration and start both PostgreSQL and Iris:

```bash
docker compose run --rm --no-deps iris python main.py --check
docker compose up -d --build
docker compose logs -f iris
```

> `docker-compose.yml` wires `DATABASE_URL` automatically to the bundled `postgres` service (override with `DOCKER_DATABASE_URL` if you use an external PostgreSQL server). Keep `./config` writable so Iris can persist auto-created role IDs into `config/bot.json` and `config/elites.json`.

### Development Checks

```bash
ruff check .
pytest -v
```
