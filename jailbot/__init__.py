"""Jail system as a self-contained discord.py extension.

Any discord.py 2.x bot can use it with ``await bot.load_extension("jailbot")``.
The host bot needs the members intent and may set ``bot.database_path``.
"""

from __future__ import annotations

from discord.ext import commands

from .db import Database
from .service import JailService


async def setup(bot: commands.Bot) -> None:
    from .cogs.commands import JailCommands
    from .cogs.events import JailEvents

    db = Database(getattr(bot, "database_path", "data/jail.db"))
    service = JailService(bot, db)
    bot.jail_service = service
    await bot.add_cog(JailCommands(bot, service))
    await bot.add_cog(JailEvents(bot, service))
