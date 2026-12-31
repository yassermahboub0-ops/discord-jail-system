"""All embeds, so the visual style lives in one place."""

from __future__ import annotations

import time

import discord

from .db import JailRecord
from .duration import format_duration

RED = discord.Colour(0xE5484D)
GREEN = discord.Colour(0x30A46C)
AMBER = discord.Colour(0xF5A524)
BLURPLE = discord.Colour(0x5865F2)
GREY = discord.Colour(0x80848E)


def notice(title: str, text: str, colour: discord.Colour = BLURPLE) -> discord.Embed:
    return discord.Embed(title=title, description=text[:4000], colour=colour)


def success(text: str) -> discord.Embed:
    return notice("✅ Done", text, GREEN)


def error(text: str) -> discord.Embed:
    return notice("⛔ Can't do that", text, RED)


def when(ts: int) -> str:
    return f"<t:{ts}:F> (<t:{ts}:R>)"


def sentence_length(record: JailRecord) -> str:
    return format_duration(record.expires_at - record.started_at if record.expires_at else 0)


def remaining(record: JailRecord) -> str:
    if record.expires_at is None:
        return "Permanent (until staff release)"
    left = record.expires_at - int(time.time())
    return format_duration(left) if left > 0 else "Expired, release in progress"


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _base(title: str, colour: discord.Colour, user: discord.abc.User | None) -> discord.Embed:
    embed = discord.Embed(title=title, colour=colour, timestamp=discord.utils.utcnow())
    if user is not None:
        embed.set_thumbnail(url=user.display_avatar.url)
    return embed


def jailed(record: JailRecord, user: discord.abc.User) -> discord.Embed:
    embed = _base("🔒 Member jailed", RED, user)
    embed.add_field(name="Member", value=f"<@{record.user_id}>")
    embed.add_field(name="Moderator", value=f"<@{record.moderator_id}>")
    embed.add_field(name="Duration", value=sentence_length(record))
    embed.add_field(name="Expires", value=when(record.expires_at) if record.expires_at else "Never",
                    inline=False)
    embed.add_field(name="Reason", value=record.reason, inline=False)
    embed.set_footer(text=f"Case #{record.id}")
    return embed


def released(record: JailRecord, user: discord.abc.User | None, moderator_id: int | None,
             expired: bool) -> discord.Embed:
    title = "⌛ Jail sentence expired" if expired else "🔓 Member released"
    embed = _base(title, GREEN, user)
    embed.add_field(name="Member", value=f"<@{record.user_id}>")
    embed.add_field(name="Released by", value=f"<@{moderator_id}>" if moderator_id else "Automatic")
    embed.add_field(name="Jailed by", value=f"<@{record.moderator_id}>")
    embed.add_field(name="Original reason", value=record.reason, inline=False)
    served = int(time.time()) - record.started_at
    embed.add_field(name="Sentence", value=sentence_length(record))
    embed.add_field(name="Time served", value=format_duration(served) if served > 0 else "0s")
    embed.add_field(name="Started", value=when(record.started_at), inline=False)
    embed.set_footer(text=f"Case #{record.id}")
    return embed


def info(record: JailRecord, user: discord.abc.User, past_count: int) -> discord.Embed:
    embed = _base("🔎 Jail information", AMBER, user)
    embed.add_field(name="Member", value=f"<@{record.user_id}>")
    embed.add_field(name="Moderator", value=f"<@{record.moderator_id}>")
    embed.add_field(name="Duration", value=sentence_length(record))
    embed.add_field(name="Started", value=when(record.started_at), inline=False)
    embed.add_field(name="Expires", value=when(record.expires_at) if record.expires_at else "Never",
                    inline=False)
    embed.add_field(name="Remaining", value=remaining(record))
    embed.add_field(name="Previous jails", value=str(past_count))
    roles = " ".join(f"<@&{r}>" for r in record.original_roles) or "None"
    embed.add_field(name="Roles held for release", value=clip(roles, 1024), inline=False)
    embed.add_field(name="Reason", value=record.reason, inline=False)
    embed.set_footer(text=f"Case #{record.id}")
    return embed


def list_line(record: JailRecord) -> str:
    ends = f"ends <t:{record.expires_at}:R>" if record.expires_at else "**permanent**"
    return (f"**#{record.id}** <@{record.user_id}> · {ends}\n"
            f"by <@{record.moderator_id}> · {clip(record.reason, 120)}")


def history_line(record: JailRecord) -> str:
    if record.active:
        state = "🔒 active"
    else:
        state = "⌛ expired" if record.release_type == "expired" else f"🔓 released by <@{record.released_by}>"
    return (f"**#{record.id}** <@{record.user_id}> · {sentence_length(record)} · {state}\n"
            f"<t:{record.started_at}:d> by <@{record.moderator_id}> · {clip(record.reason, 120)}")
