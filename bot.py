"""Entry point: python bot.py"""

from __future__ import annotations

import logging
import os
import sys

import discord
from discord.ext import commands
from dotenv import load_dotenv


class JailBot(commands.Bot):
    def __init__(self, database_path: str, dev_guild_id: int | None = None) -> None:
        intents = discord.Intents.default()
        intents.members = True  # privileged: enable "Server Members Intent"
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            help_command=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.database_path = database_path
        self.dev_guild_id = dev_guild_id

    async def setup_hook(self) -> None:
        await self.load_extension("jailbot")
        if self.dev_guild_id:
            guild = discord.Object(id=self.dev_guild_id)
            self.tree.copy_global_to(guild=guild)
            # Publish only to the dev server, so commands don't show up twice.
            self.tree.clear_commands(guild=None)
            await self.tree.sync()
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

    async def on_ready(self) -> None:
        logging.getLogger("jailbot").info("Logged in as %s (%s)", self.user, self.user.id)


def main() -> None:
    load_dotenv()
    level = os.getenv("LOG_LEVEL", "INFO").upper()
    discord.utils.setup_logging(level=getattr(logging, level, logging.INFO), root=True)

    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        sys.exit("DISCORD_TOKEN is missing. Copy .env.example to .env and add your bot token.")
    guild_id = os.getenv("GUILD_ID", "").strip()
    if guild_id and not guild_id.isdigit():
        sys.exit("GUILD_ID must be a number (or empty).")

    bot = JailBot(os.getenv("DATABASE_PATH") or "data/jail.db", int(guild_id) if guild_id else None)
    try:
        bot.run(token, log_handler=None)
    except discord.LoginFailure:
        sys.exit("Discord rejected the token. Reset it in the Developer Portal and update .env.")
    except discord.PrivilegedIntentsRequired:
        sys.exit("Enable 'Server Members Intent' for your bot in the Developer Portal (Bot tab).")


if __name__ == "__main__":
    main()
