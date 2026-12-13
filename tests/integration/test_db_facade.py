"""Integration tests for DBManager repository wiring."""

from iris.db import DBManager


def test_db_manager_exposes_all_repositories_and_methods():
    db = DBManager("postgresql://user:pass@localhost/db")
    expected_repo_methods = {
        "activity": ["get_all_guild_data", "get_membership_logs", "get_role_history", "ensure_users_exist"],
        "voice": ["get_stream_history", "get_active_voice_sessions"],
        "games": ["get_game_top_players", "get_all_unique_games"],
        "elites": ["get_elite_log_summary", "get_weekly_elite_stats"],
        "analytics": ["reset_database", "reset_tracked_games", "reset_elite_history_data", "reset_reaction_role_messages"],
        "archive": ["insert_messages_batch", "get_sync_state", "update_sync_state", "insert_message", "update_message_content", "get_message", "prune_database"],
    }
    for repo_attr, methods in expected_repo_methods.items():
        repo = getattr(db, repo_attr)
        for method in methods:
            assert callable(getattr(repo, method)), f"Missing {repo_attr}.{method}"
