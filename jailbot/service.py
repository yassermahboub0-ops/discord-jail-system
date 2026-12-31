"""Jail / release logic, independent of the slash commands."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass, field

import discord

from . import embeds, resources
from .db import Database, JailRecord
from .errors import JailError
from .permissions import check_can_jail, check_can_release

log = logging.getLogger("jailbot.service")

RETRY_SECONDS = 300


@dataclass
class Outcome:
    record: JailRecord
    notes: list[str] = field(default_factory=list)


class JailService:
    def __init__(self, bot: discord.Client, db: Database) -> None:
        self.bot = bot
        self.db = db
        self._member_locks: defaultdict[tuple[int, int], asyncio.Lock] = defaultdict(asyncio.Lock)
        self._guild_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    def lock(self, guild_id: int, user_id: int) -> asyncio.Lock:
        return self._member_locks[(guild_id, user_id)]

    async def ensure_resources(self, guild: discord.Guild) -> resources.SetupReport:
        async with self._guild_locks[guild.id]:
            return await resources.ensure_resources(guild, self.db)

    def jail_role(self, guild: discord.Guild) -> discord.Role:
        config = self.db.get_config(guild.id)
        role = guild.get_role(config.jail_role_id) if config.jail_role_id else None
        if role is None or config.staff_role_id is None:
            raise JailError("The jail system isn't set up (or the jail role was deleted). "
                            "An administrator needs to run `/jail setup`.")
        return role

    async def fetch_member(self, guild: discord.Guild, user_id: int) -> discord.Member | None:
        member = guild.get_member(user_id)
        if member is not None:
            return member
        try:
            return await guild.fetch_member(user_id)
        except discord.NotFound:
            return None

    # -- jailing ------------------------------------------------------------
    async def jail(self, actor: discord.Member, target: discord.Member, reason: str,
                   duration: int) -> Outcome:
        guild = target.guild
        reason = reason.strip()
        if not reason:
            raise JailError("A reason is required.")
        async with self.lock(guild.id, target.id):
            role = self.jail_role(guild)
            resources.check_jail_role(role, self.db.get_config(guild.id))
            check_can_jail(actor, target)
            if self.db.active_record(guild.id, target.id):
                raise JailError(f"{target.mention} is already jailed. Use `/jailinfo` to see the sentence.")

            removable = [r for r in target.roles if r.is_assignable() and r != role]
            kept = [r for r in target.roles if not r.is_default() and r not in removable and r != role]
            original = [r.id for r in removable]
            # A release that happened while they were away still owes them these roles.
            pending = self.db.pending_restores(guild.id, target.id)
            for old in pending:
                original += [r for r in old.original_roles if r not in original]

            try:
                record = self.db.create_record(guild.id, target.id, actor.id, reason[:500], original, duration)
            except sqlite3.IntegrityError:
                raise JailError(f"{target.mention} is already jailed.") from None
            # Saved before touching Discord, so a crash can never lose the roles.
            try:
                updated = await target.edit(roles=[*kept, role], reason=f"Jailed by {actor}: {reason}"[:500])
            except discord.HTTPException as exc:
                self.db.delete_record(record.id)
                raise JailError(f"Discord refused the role change: {exc.text or exc}") from exc
            for old in pending:
                self.db.clear_pending(old.id)

            outcome = Outcome(record)
            member = updated or target
            failed = await resources.lock_leaks(member, self.db)
            if failed:
                outcome.notes.append("I couldn't hide these channels from them: "
                                     + ", ".join(f"#{n}" for n in failed[:10]))
            if kept:
                outcome.notes.append("Kept (I can't manage them): " + ", ".join(r.name for r in kept))
            await self._disconnect(member)

        embed = embeds.jailed(record, target)
        if not await self.send_dm(target, embed, f"You have been jailed in **{guild.name}**."):
            outcome.notes.append("Their DMs are closed, so they weren't messaged.")
        await self.send_to_room(guild, embed, content=target.mention, ping=target)
        await self.send_to_log(guild, embed)
        return outcome

    async def _disconnect(self, member: discord.Member) -> None:
        if member.voice and member.voice.channel:
            try:
                await member.move_to(None, reason="Jailed")
            except discord.HTTPException as exc:
                log.warning("Could not disconnect %s from voice: %s", member.id, exc)

    # -- releasing -------------------------------------------------------------
    async def release(self, guild: discord.Guild, user_id: int,
                      actor: discord.Member | None = None) -> Outcome:
        """actor=None means the sentence expired."""
        async with self.lock(guild.id, user_id):
            record = self.db.active_record(guild.id, user_id)
            if record is None:
                raise JailError("That member isn't jailed.")
            if actor is not None:
                check_can_release(actor, user_id, record.original_roles)
            elif record.expires_at is None or record.expires_at > time.time():
                raise JailError("That sentence hasn't expired.")

            member = await self.fetch_member(guild, user_id)
            notes: list[str] = []
            if member is not None:
                notes = await self._restore(member, record)
            else:
                notes.append("They're not in the server; roles will be restored if they rejoin.")
            await resources.unlock_member(guild, user_id, self.db)
            self.db.release(record.id, actor.id if actor else None,
                            "manual" if actor else "expired", restore_pending=member is None)
            record = self.db.get_record(record.id)

        moderator_id = actor.id if actor else None
        user: discord.abc.User | None = member or self.bot.get_user(user_id)
        embed = embeds.released(record, user, moderator_id, expired=actor is None)
        if member is not None:
            text = (f"Your jail sentence in **{guild.name}** has ended." if actor is None
                    else f"You have been released from jail in **{guild.name}**.")
            await self.send_dm(member, embed, text)
        await self.send_to_room(guild, embed)
        await self.send_to_log(guild, embed)
        return Outcome(record, notes)

    async def _restore(self, member: discord.Member, record: JailRecord) -> list[str]:
        guild = member.guild
        config = self.db.get_config(guild.id)
        roles = {r.id: r for r in member.roles if not r.is_default()}
        roles.pop(config.jail_role_id, None)
        skipped = []
        for role_id in record.original_roles:
            role = guild.get_role(role_id)
            if role is None:
                skipped.append(f"a deleted role ({role_id})")
            elif role.id in roles:
                continue
            elif role.is_assignable():
                roles[role.id] = role
            else:
                skipped.append(role.name)
        try:
            await member.edit(roles=list(roles.values()), reason=f"Released from jail (case #{record.id})")
        except discord.NotFound:
            raise JailError("They left the server during the release. Try again.") from None
        except discord.HTTPException as exc:
            raise JailError(f"Discord refused to restore their roles: {exc.text or exc}. "
                            "Check my **Manage Roles** permission and role position.") from exc
        return ["Couldn't restore: " + ", ".join(skipped)] if skipped else []

    async def process_due(self) -> None:
        for record in self.db.due_records(int(time.time())):
            guild = self.bot.get_guild(record.guild_id)
            if guild is None or guild.unavailable:
                continue
            try:
                await self.release(guild, record.user_id)
            except Exception as exc:  # one failure must not block the other sentences
                if self.db.active_record(record.guild_id, record.user_id) is None:
                    continue  # someone else released it in the meantime
                first_failure = record.retry_at is None
                self.db.set_retry(record.id, int(time.time()) + RETRY_SECONDS)
                log.warning("Auto-release of case %s failed: %s", record.id, exc,
                            exc_info=not isinstance(exc, JailError))
                if first_failure:
                    await self.send_to_log(guild, embeds.notice(
                        "⚠️ Automatic release failed",
                        f"Case #{record.id} (<@{record.user_id}>): {exc}\nI'll retry every 5 minutes.",
                        embeds.AMBER), fallback_room=True)

    # -- staying consistent ------------------------------------------------------
    async def enforce(self, member: discord.Member) -> None:
        """Re-apply an active sentence (rejoin, restart, role removed by hand)."""
        guild = member.guild
        async with self.lock(guild.id, member.id):
            if not self.db.active_record(guild.id, member.id):
                return
            config = self.db.get_config(guild.id)
            role = guild.get_role(config.jail_role_id) if config.jail_role_id else None
            if role is None:
                return
            if member.get_role(role.id) is None:
                try:
                    await member.add_roles(role, reason="Active jail sentence")
                except discord.HTTPException as exc:
                    log.warning("Could not re-jail %s: %s", member.id, exc)
                    return
                member = guild.get_member(member.id) or member
            await resources.lock_leaks(member, self.db)

    async def restore_rejoined(self, member: discord.Member) -> None:
        guild = member.guild
        async with self.lock(guild.id, member.id):
            for record in self.db.pending_restores(guild.id, member.id):
                try:
                    await self._restore(member, record)
                except JailError as exc:
                    log.warning("Deferred restore failed for %s: %s", member.id, exc)
                    continue
                self.db.clear_pending(record.id)
                member = guild.get_member(member.id) or member

    async def recover(self, guild: discord.Guild) -> None:
        """Run after a (re)connect: catch up on everything that happened while offline."""
        config = self.db.get_config(guild.id)
        if config.staff_role_id is None:
            return
        await self.process_due()
        if self.db.active_records(guild.id):
            try:
                await self.ensure_resources(guild)
            except (JailError, discord.HTTPException) as exc:
                log.warning("Could not repair jail resources in %s: %s", guild.id, exc)
        for record in self.db.active_records(guild.id):
            member = await self.fetch_member(guild, record.user_id)
            if member is not None:
                await self.enforce(member)
        for record in self.db.pending_restores(guild.id):
            member = await self.fetch_member(guild, record.user_id)
            if member is not None:
                await self.restore_rejoined(member)

    # -- messaging (all best effort) ---------------------------------------------
    async def send_dm(self, member: discord.Member, embed: discord.Embed, content: str) -> bool:
        try:
            await member.send(content, embed=embed)
            return True
        except discord.HTTPException:
            return False

    async def _send(self, channel, embed: discord.Embed, content=None, ping=None) -> None:
        if not isinstance(channel, discord.TextChannel):
            return
        mentions = discord.AllowedMentions(everyone=False, roles=False, users=[ping] if ping else False)
        try:
            await channel.send(content, embed=embed, allowed_mentions=mentions)
        except discord.HTTPException as exc:
            log.warning("Could not post in #%s: %s", channel.name, exc)

    async def send_to_room(self, guild, embed, content=None, ping=None) -> None:
        config = self.db.get_config(guild.id)
        if config.room_id:
            await self._send(guild.get_channel(config.room_id), embed, content, ping)

    async def send_to_log(self, guild, embed, *, fallback_room: bool = False) -> None:
        config = self.db.get_config(guild.id)
        if config.log_channel_id:
            await self._send(guild.get_channel(config.log_channel_id), embed)
        elif fallback_room:
            await self.send_to_room(guild, embed)
