"""The Jailed role, category, room and channel permissions.

Only two kinds of overwrite are ever written outside the jail category:
the Jailed role's own entry, and (for leaks only) a jailed member's view_channel.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import discord

from .db import Database, GuildConfig
from .errors import JailError

log = logging.getLogger("jailbot.resources")

ROLE_NAME = "🔒 Jailed"
CATEGORY_NAME = "🔒 JAIL SYSTEM"
ROOM_NAME = "🔐・jail-room"


@dataclass
class SetupReport:
    created: list[str] = field(default_factory=list)
    reused: list[str] = field(default_factory=list)
    failed_channels: list[str] = field(default_factory=list)


def check_jail_role(role: discord.Role, config: GuildConfig) -> None:
    if role.is_default() or role.managed:
        raise JailError("That role can't be used as the jail role.")
    if role.id == config.staff_role_id:
        raise JailError("The staff role can't also be the jail role.")
    if role >= role.guild.me.top_role:
        raise JailError(f"**{role.name}** is equal to or above my highest role. "
                        "Move my bot role above it in **Server Settings → Roles**.")


def find_role(guild: discord.Guild, config: GuildConfig) -> discord.Role | None:
    role = guild.get_role(config.jail_role_id) if config.jail_role_id else None
    if role:
        return role
    named = discord.utils.get(guild.roles, name=ROLE_NAME)
    # Never adopt a same-named role that ordinary members already hold.
    if named and not named.managed and named.id != config.staff_role_id and not named.members:
        return named
    return None


def room_overwrites(guild: discord.Guild, config: GuildConfig, role: discord.Role,
                    current: dict, *, category: bool) -> dict:
    """Our entries merged over whatever is already there."""
    talk = not config.room_locked
    result = dict(current)
    result[guild.default_role] = discord.PermissionOverwrite(view_channel=False)
    result[role] = discord.PermissionOverwrite(
        view_channel=True, read_message_history=True,
        send_messages=talk, add_reactions=talk,
        send_messages_in_threads=False, create_public_threads=False,
        create_private_threads=False, manage_channels=False, manage_messages=False,
        mention_everyone=False,
    )
    staff = guild.get_role(config.staff_role_id) if config.staff_role_id else None
    if staff and not staff.is_default():
        result[staff] = discord.PermissionOverwrite(
            view_channel=True, read_message_history=True, send_messages=True,
            manage_messages=True, manage_channels=True,
        )
    result[guild.me] = discord.PermissionOverwrite(
        view_channel=True, read_message_history=True, send_messages=True,
        embed_links=True, manage_channels=True, manage_messages=True,
    )
    return result


async def restrict_channel(channel: discord.abc.GuildChannel, role: discord.Role) -> bool:
    """Hide one ordinary channel from the Jailed role. False if Discord refused."""
    current = channel.overwrites_for(role)
    if current.view_channel is False:
        return True
    current.view_channel = False
    try:
        await channel.set_permissions(role, overwrite=current, reason="Jail system: hide from jailed members")
    except discord.HTTPException as exc:
        log.warning("Could not restrict #%s in %s: %s", channel.name, channel.guild.id, exc)
        return False
    return True


def is_jail_channel(channel: discord.abc.GuildChannel, config: GuildConfig) -> bool:
    return channel.id in (config.category_id, config.room_id)


async def ensure_resources(guild: discord.Guild, db: Database) -> SetupReport:
    """Create or repair everything. Safe to run repeatedly."""
    report = SetupReport()
    config = db.get_config(guild.id)

    role = find_role(guild, config)
    if role is None:
        role = await guild.create_role(name=ROLE_NAME, permissions=discord.Permissions.none(),
                                       colour=discord.Colour.dark_grey(), reason="Jail system setup")
        report.created.append(f"Role {ROLE_NAME}")
    else:
        check_jail_role(role, config)
        if role.permissions.value:
            await role.edit(permissions=discord.Permissions.none(), reason="Jail role must grant nothing")
        report.reused.append(f"Role {role.name}")
    db.set_config(guild.id, jail_role_id=role.id)

    category = guild.get_channel(config.category_id) if config.category_id else None
    if not isinstance(category, discord.CategoryChannel):
        category = discord.utils.get(guild.categories, name=CATEGORY_NAME)
    if category is None:
        category = await guild.create_category(
            CATEGORY_NAME, overwrites=room_overwrites(guild, config, role, {}, category=True),
            reason="Jail system setup")
        report.created.append(f"Category {CATEGORY_NAME}")
    else:
        await category.edit(overwrites=room_overwrites(guild, config, role, category.overwrites, category=True),
                            reason="Jail system repair")
        report.reused.append(f"Category {category.name}")
    db.set_config(guild.id, category_id=category.id)

    room = guild.get_channel(config.room_id) if config.room_id else None
    if not isinstance(room, discord.TextChannel):
        room = discord.utils.get(category.text_channels, name=ROOM_NAME)
    if room is None:
        room = await guild.create_text_channel(
            ROOM_NAME, category=category, topic="Jailed members can talk to staff here.",
            overwrites=room_overwrites(guild, config, role, {}, category=False),
            reason="Jail system setup")
        report.created.append(f"Channel {ROOM_NAME}")
    else:
        await room.edit(category=category,
                        overwrites=room_overwrites(guild, config, role, room.overwrites, category=False),
                        reason="Jail system repair")
        report.reused.append(f"Channel {room.name}")
    db.set_config(guild.id, room_id=room.id)

    config = db.get_config(guild.id)
    # Categories first, so channels synced to them stay synced.
    for channel in sorted(guild.channels, key=lambda c: not isinstance(c, discord.CategoryChannel)):
        if not is_jail_channel(channel, config) and channel.id not in (category.id, room.id):
            if not await restrict_channel(channel, role):
                report.failed_channels.append(channel.name)
    return report


async def lock_leaks(member: discord.Member, db: Database) -> list[str]:
    """Hide channels a jailed member can still see (via kept roles or personal overwrites).

    Returns the channels that could not be hidden.
    """
    guild = member.guild
    config = db.get_config(guild.id)
    failed = []
    for channel in guild.channels:
        if is_jail_channel(channel, config) or not channel.permissions_for(member).view_channel:
            continue
        had_entry = any(target.id == member.id for target in channel.overwrites)
        current = channel.overwrites_for(member)
        prior = current.view_channel
        current.view_channel = False
        db.add_lock(guild.id, member.id, channel.id, had_entry, prior)
        try:
            await channel.set_permissions(member, overwrite=current, reason="Jail system: member is jailed")
        except discord.HTTPException:
            db.remove_lock(guild.id, member.id, channel.id)
            failed.append(channel.name)
    return failed


async def unlock_member(guild: discord.Guild, user_id: int, db: Database) -> None:
    """Undo lock_leaks. Works even if the member has left."""
    for row in db.get_locks(guild.id, user_id):
        channel = guild.get_channel(row["channel_id"])
        if channel is not None:
            target = next((t for t in channel.overwrites if t.id == user_id), None)
            if target is not None:
                current = channel.overwrites_for(target)
                current.view_channel = None if row["prior_view"] is None else bool(row["prior_view"])
                remove = current.is_empty() and not row["had_entry"]
                try:
                    await channel.set_permissions(target, overwrite=None if remove else current,
                                                  reason="Jail system: member released")
                except discord.NotFound:
                    pass
                except discord.HTTPException as exc:
                    log.warning("Could not restore #%s for %s: %s", channel.name, user_id, exc)
                    continue  # keep the row and retry on the next release/recovery
        db.remove_lock(guild.id, user_id, row["channel_id"])
