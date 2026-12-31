"""Who may do what, and whether the bot is able to do it."""

from __future__ import annotations

import discord

from .db import GuildConfig
from .errors import JailError


def is_admin(member: discord.Member) -> bool:
    return member.id == member.guild.owner_id or member.guild_permissions.administrator


def is_staff(member: discord.Member, config: GuildConfig) -> bool:
    if is_admin(member):
        return True
    return config.staff_role_id is not None and member.get_role(config.staff_role_id) is not None


REQUIRED_BOT_PERMISSIONS = (
    "view_channel", "manage_roles", "manage_channels", "send_messages", "embed_links",
    "read_message_history", "manage_messages", "move_members", "add_reactions", "mention_everyone",
    "create_public_threads", "create_private_threads", "send_messages_in_threads",
)


def missing_bot_permissions(guild: discord.Guild) -> list[str]:
    have = guild.me.guild_permissions
    return [p.replace("_", " ").title() for p in REQUIRED_BOT_PERMISSIONS if not getattr(have, p)]


def check_can_jail(actor: discord.Member, target: discord.Member) -> None:
    guild = target.guild
    me = guild.me
    if target.id == actor.id:
        raise JailError("You can't jail yourself.")
    if target.id == guild.owner_id:
        raise JailError("The server owner can't be jailed.")
    if target.id == me.id:
        raise JailError("I can't jail myself.")
    if target.bot:
        raise JailError("Bots can't be jailed.")
    if actor.id != guild.owner_id and target.top_role >= actor.top_role:
        raise JailError("That member's highest role is equal to or above yours.")
    if not me.guild_permissions.manage_roles:
        raise JailError("I'm missing the **Manage Roles** permission.")
    if target.top_role >= me.top_role:
        raise JailError("That member's highest role is equal to or above mine. "
                        "Move my bot role higher in **Server Settings → Roles**.")
    # Administrator bypasses every channel restriction, so it must be removable.
    for role in target.roles:
        if role.permissions.administrator and not role.is_assignable():
            raise JailError(f"**{role.name}** gives Administrator and I can't remove it, "
                            "so jail would have no effect.")


def check_can_release(actor: discord.Member, user_id: int, original_roles: list[int]) -> None:
    guild = actor.guild
    if user_id == actor.id:
        raise JailError("You can't release yourself.")
    if is_admin(actor):
        return
    highest = max((r for r in map(guild.get_role, original_roles) if r), default=None)
    if highest is not None and highest >= actor.top_role:
        raise JailError("That member normally ranks equal to or above you, so an administrator "
                        "(or higher-ranked staff) has to release them.")
