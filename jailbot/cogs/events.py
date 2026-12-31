"""Expiry timer, restart recovery and keeping jail restrictions intact."""

from __future__ import annotations

import asyncio
import logging

import discord
from discord.ext import commands, tasks

from .. import resources
from ..service import JailService

log = logging.getLogger("jailbot.events")

CHECK_SECONDS = 10


class JailEvents(commands.Cog):
    def __init__(self, bot: commands.Bot, service: JailService) -> None:
        self.bot = bot
        self.service = service
        self._recovery: asyncio.Task | None = None

    async def cog_load(self) -> None:
        self.expiry_loop.start()

    async def cog_unload(self) -> None:
        self.expiry_loop.cancel()
        if self._recovery:
            self._recovery.cancel()

    @tasks.loop(seconds=CHECK_SECONDS)
    async def expiry_loop(self) -> None:
        try:
            await self.service.process_due()
        except Exception:
            log.exception("Expiry check failed")

    @expiry_loop.before_loop
    async def before_expiry(self) -> None:
        await self.bot.wait_until_ready()

    async def recover_all(self) -> None:
        for guild in list(self.bot.guilds):
            try:
                await self.service.recover(guild)
            except Exception:
                log.exception("Recovery failed for guild %s", guild.id)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._recovery is None or self._recovery.done():
            self._recovery = asyncio.create_task(self.recover_all())

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if self.service.db.active_record(member.guild.id, member.id):
            await self.service.enforce(member)
        else:
            await self.service.restore_rejoined(member)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        # Roles granted during a sentence are kept, but must not re-open channels.
        if before.roles != after.roles and self.service.db.active_record(after.guild.id, after.id):
            await self.service.enforce(after)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        config = self.service.db.get_config(channel.guild.id)
        role = channel.guild.get_role(config.jail_role_id) if config.jail_role_id else None
        if role is None or resources.is_jail_channel(channel, config):
            return
        if channel.name in (resources.CATEGORY_NAME, resources.ROOM_NAME):
            return  # being created by setup; its ID isn't saved yet
        await resources.restrict_channel(channel, role)

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before, after) -> None:
        config = self.service.db.get_config(after.guild.id)
        role = after.guild.get_role(config.jail_role_id) if config.jail_role_id else None
        if role is None or resources.is_jail_channel(after, config) or before.overwrites == after.overwrites:
            return
        await resources.restrict_channel(after, role)
        for record in self.service.db.active_records(after.guild.id):
            member = after.guild.get_member(record.user_id)
            if member and after.permissions_for(member).view_channel:
                await self.service.enforce(member)
