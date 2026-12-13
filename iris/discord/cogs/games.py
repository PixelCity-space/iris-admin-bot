import discord
from discord import app_commands

from iris.config import Config, Messages
from iris.discord.base import IrisCog
from iris.discord.checks import is_owner_slash
from iris.utils import text_to_discord_file, utc_now


class GamesCog(IrisCog):
    def __init__(self, bot):
        self.db = bot.db
        self.tracker = bot.tracker
        super().__init__(bot)

    @app_commands.command(name="add-game", description=Messages.CMD_ADD_GAME_DESC)
    @app_commands.describe(search_name=Messages.CMD_ADD_GAME_NAME_DESC, role_suffix=Messages.CMD_ADD_GAME_SUFFIX_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def add_game(self, interaction: discord.Interaction, search_name: str, role_suffix: str):
        await self.db.games.add_tracked_game(interaction.guild_id, search_name, role_suffix)
        await self.tracker.load_franchises()
        await interaction.response.send_message(
            Messages.GAME_ADDED.format(name=search_name, suffix=role_suffix),
            ephemeral=True,
        )

    @app_commands.command(name="remove-game", description=Messages.CMD_REMOVE_GAME_DESC)
    @app_commands.describe(search_name=Messages.CMD_REMOVE_GAME_NAME_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def remove_game(self, interaction: discord.Interaction, search_name: str):
        await self.db.games.remove_tracked_game(interaction.guild_id, search_name)
        await self.tracker.load_franchises()
        await interaction.response.send_message(Messages.GAME_REMOVED.format(name=search_name), ephemeral=True)

    @remove_game.autocomplete("search_name")
    async def remove_game_autocomplete(self, interaction: discord.Interaction, current: str):
        games = await self.db.games.get_tracked_games(interaction.guild_id)
        return [
            app_commands.Choice(name=name, value=name)
            for name in games.keys()
            if current.lower() in name.lower()
        ][:25]

    @app_commands.command(name="list-games", description=Messages.CMD_LIST_GAMES_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def list_games(self, interaction: discord.Interaction):
        games = await self.db.games.get_tracked_games(interaction.guild_id)
        if not games:
            await interaction.response.send_message(Messages.GAME_LIST_EMPTY, ephemeral=True)
            return

        desc = "\n".join([f"• `{sub}` ➔ `Player: {suf}`" for sub, suf in games.items()])
        embed = discord.Embed(title=Messages.GAME_LIST_TITLE, description=desc, color=Config.COLOR_SUCCESS)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="game-stats-report", description=Messages.CMD_GAME_REPORT_DESC)
    @app_commands.describe(timeframe=Messages.CMD_GAME_REPORT_TF_DESC)
    @app_commands.default_permissions(administrator=True)
    @is_owner_slash()
    async def game_stats_report(self, interaction: discord.Interaction, timeframe: str = "alltime"):
        await interaction.response.defer(ephemeral=True)
        stats = await self.db.games.get_game_stats_report(interaction.guild_id, timeframe)
        if not stats:
            await interaction.followup.send(Messages.GAME_REPORT_EMPTY, ephemeral=True)
            return

        now = utc_now().strftime("%Y-%m-%d %H:%M")
        title = Messages.GAME_POP_MONTHLY if timeframe == "monthly" else Messages.GAME_POP_ALLTIME
        lines = [
            Messages.GAME_POP_TITLE.format(tf=title),
            Messages.GAME_POP_GEN.format(now=now),
            "",
            Messages.GAME_POP_HEADER,
            "-" * 60,
        ]

        for row in stats:
            display_name = row["display_name"]
            user_count = row["user_count"]
            total_mins = row["total_minutes"]
            lines.append(f"{display_name[:35]:<35} | {user_count:<5} | {int(total_mins or 0):<10}")

        file = text_to_discord_file("\n".join(lines), f"game_stats_{timeframe}_{interaction.guild_id}.txt")
        await interaction.followup.send(
            content=Messages.GAME_REPORT_DONE.format(tf=timeframe, count=len(stats)),
            file=file,
            ephemeral=True,
        )


async def setup(bot):
    await bot.add_cog(GamesCog(bot))

