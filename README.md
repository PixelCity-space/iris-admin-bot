# Iris Bot - Server Activity Tracker

Iris is a modular Discord activity tracker, analytics, and community engagement bot backed by PostgreSQL (`asyncpg`).

## Features

- **Tracking & Points:** Scores messages, reactions, shared media, voice activity (with mute/deafen/AFK/stream/video awareness), and auto-awards Basic Member roles.
- **Games & Player Roles:** Real-time presence tracking for games and Spotify listening, franchise mapping, and automatic Player role assignment/cleanup.
- **Weekly Elites & GOAT:** Automated Monday awards across SpotiViber, GodGamer (Hardcore & Variety), Sharing is Caring, and MemeLord, plus Hall of Fame (GOAT) progression.
- **Profiles & Leaderboards:** `/top` and `/me` interactive LayoutViews with 7-day PNG activity charts.
- **Linked Accounts:** Aggregates activity and roles across main and alt accounts via `/link-alt`.
- **Welcome / Leave / Boost Cards:** Customizable PNG cards or Discord embeds on member join, leave, and server boost.
- **Reaction & Button Roles:** Persistent role selection menus configured in `config/config.json`.
- **Server Analytics & Reports:** `/server-analysis` heatmaps and bar charts plus downloadable `.txt` reports (`/status-report`, `/game-details`, `/stream-history`, `/membership-logs`, `/game-role-report`).
- **Audit Logging & Message Archive:** Detailed guild event logs and historical PostgreSQL message archiving.
- **Localization:** English and Hungarian translations in `config/locales/`.

## Setup

1. Install Python 3.11 or newer.
2. Install dependencies: `pip install -e .` (or `pip install .`).
3. Copy `.env.example` to `.env` and set `DISCORD_TOKEN` and `DATABASE_URL`.
4. Configure roles, channels, and features in `config/config.json`.
5. Run the bot via `python main.py` or `python -m iris`.

## Architecture

- `main.py` / `iris/__main__.py` — Thin entry points.
- `iris/bot.py` — `IrisBot` lifecycle, shared HTTP session, and extension loader.
- `iris/config/` — Configuration (`settings.py`), logging (`logging.py`), and i18n (`i18n.py`).
- `iris/db/` — `DBManager` facade, schema setup, and domain repositories.
- `iris/services/` — Business logic (`activity.py`, `game_tracker.py`, `stats.py`, `notifications.py`).
- `iris/rendering/` — Off-thread PIL cards (`cards.py`) and Matplotlib charts (`charts.py`).
- `iris/ui/` — Discord `LayoutView`s, modals, icons, and help builder.
- `iris/discord/` — `IrisCog` base class, permission checks, and feature cogs under `iris/discord/cogs/`.
- `config/` & `assets/` — `config.json`, `locales/*.json`, and fonts.
