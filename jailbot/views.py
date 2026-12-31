"""Dropdowns, buttons and modals."""

from __future__ import annotations

import logging

import discord

from . import embeds
from .duration import DurationError, format_duration, parse_duration
from .errors import JailError
from .permissions import is_admin, is_staff, missing_bot_permissions

log = logging.getLogger("jailbot.views")


async def reply(interaction: discord.Interaction, embed: discord.Embed, **kwargs) -> None:
    kwargs.setdefault("ephemeral", True)
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, **kwargs)
    else:
        await interaction.response.send_message(embed=embed, **kwargs)


async def report_error(interaction: discord.Interaction, exc: BaseException) -> None:
    if isinstance(exc, (JailError, DurationError)):
        message = str(exc)
    elif isinstance(exc, discord.Forbidden):
        message = "Discord says I don't have permission. Check my permissions and role position."
    else:
        log.error("Unhandled error", exc_info=exc)
        message = "Something went wrong. The details are in the bot's log."
    try:
        await reply(interaction, embeds.error(message))
    except discord.HTTPException:
        log.warning("Could not deliver an error message")


def require_admin(interaction: discord.Interaction) -> None:
    if interaction.guild is None or not is_admin(interaction.user):
        raise JailError("Only server administrators can use this.")


def require_staff(service, interaction: discord.Interaction) -> None:
    if interaction.guild is None:
        raise JailError("Use this inside a server.")
    member = interaction.user
    if not is_staff(member, service.db.get_config(interaction.guild.id)):
        raise JailError("Only the jail staff role and administrators can use this.")
    if not is_admin(member) and service.db.active_record(interaction.guild.id, member.id):
        raise JailError("You can't use staff commands while you're jailed.")


class OwnedView(discord.ui.View):
    """Only the person who opened the menu can use it."""

    def __init__(self, owner_id: int, timeout: float = 180) -> None:
        super().__init__(timeout=timeout)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await reply(interaction, embeds.error("This menu belongs to someone else."))
        return False

    async def on_error(self, interaction, error, item) -> None:
        await report_error(interaction, error)


def validate_staff_role(service, guild: discord.Guild, role: discord.Role) -> None:
    if role.is_default():
        raise JailError("@everyone can't be the staff role.")
    if role.managed:
        raise JailError("That role belongs to an integration. Pick your own moderator role.")
    if role.id == service.db.get_config(guild.id).jail_role_id:
        raise JailError("The jail role can't be the staff role.")


async def save_staff_role(service, interaction: discord.Interaction, role: discord.Role) -> None:
    """Store the choice. The role itself is never edited."""
    require_admin(interaction)
    guild = interaction.guild
    validate_staff_role(service, guild, role)
    await interaction.response.defer(ephemeral=True, thinking=True)
    old_id = service.db.get_config(guild.id).staff_role_id
    service.db.set_config(guild.id, staff_role_id=role.id)
    config = service.db.get_config(guild.id)
    note = ""
    if config.room_id and guild.get_channel(config.room_id):
        old = guild.get_role(old_id) if old_id and old_id != role.id else None
        if old:  # withdraw the room access we had given the previous role
            for channel_id in (config.category_id, config.room_id):
                channel = guild.get_channel(channel_id)
                if channel:
                    await channel.set_permissions(old, overwrite=None, reason="Jail staff role changed")
        await service.ensure_resources(guild)
        note = " Jail Room access was updated."
    await reply(interaction, embeds.success(f"Jail staff role is now {role.mention}.{note}"))


class SetupView(OwnedView):
    def __init__(self, service, owner_id: int) -> None:
        super().__init__(owner_id)
        self.service = service
        self.done = False

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Choose your existing staff role…",
                       custom_id="jail_setup_role")
    async def choose(self, interaction: discord.Interaction, select: discord.ui.RoleSelect) -> None:
        require_admin(interaction)
        if self.done:
            raise JailError("Setup is already running.")
        guild = interaction.guild
        role = guild.get_role(select.values[0].id)
        if role is None:
            raise JailError("That role no longer exists.")
        validate_staff_role(self.service, guild, role)
        missing = missing_bot_permissions(guild)
        if missing:
            raise JailError("Give my role these permissions, then run setup again: " + ", ".join(missing))
        self.done = True
        await interaction.response.defer(ephemeral=True, thinking=True)
        previous = self.service.db.get_config(guild.id).staff_role_id
        self.service.db.set_config(guild.id, staff_role_id=role.id)
        try:
            config = self.service.db.get_config(guild.id)
            if previous and previous != role.id and (old := guild.get_role(previous)):
                for channel_id in (config.category_id, config.room_id):
                    if channel_id and (channel := guild.get_channel(channel_id)):
                        await channel.set_permissions(old, overwrite=None, reason="Jail staff role changed")
            report = await self.service.ensure_resources(guild)
        except Exception:
            self.done = False
            raise
        self.stop()
        config = self.service.db.get_config(guild.id)
        embed = embeds.notice("✅ Jail system ready", "Staff can now use `/jail member`.", embeds.GREEN)
        embed.add_field(name="Staff role", value=role.mention)
        embed.add_field(name="Jail role", value=f"<@&{config.jail_role_id}>")
        embed.add_field(name="Jail Room", value=f"<#{config.room_id}>")
        if report.created:
            embed.add_field(name="Created", value="\n".join(report.created), inline=False)
        if report.reused:
            embed.add_field(name="Already existed (checked and repaired)",
                            value="\n".join(report.reused), inline=False)
        if report.failed_channels:
            embed.add_field(name="⚠️ Private channels I can't edit (give my role View Channel there, then rerun setup)", inline=False,
                            value=embeds.clip(", ".join(report.failed_channels), 1024))
        await reply(interaction, embed)


class StaffRoleView(OwnedView):
    def __init__(self, service, owner_id: int) -> None:
        super().__init__(owner_id)
        self.service = service

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Choose your existing staff role…",
                       custom_id="jail_staff_role")
    async def choose(self, interaction: discord.Interaction, select: discord.ui.RoleSelect) -> None:
        role = interaction.guild.get_role(select.values[0].id)
        if role is None:
            raise JailError("That role no longer exists.")
        await save_staff_role(self.service, interaction, role)


class DurationModal(discord.ui.Modal, title="Default jail duration"):
    value = discord.ui.TextInput(label="Duration (30m, 24h, 7d, permanent)", max_length=30,
                                 custom_id="duration_value")

    def __init__(self, service) -> None:
        super().__init__()
        self.service = service

    async def on_submit(self, interaction: discord.Interaction) -> None:
        require_admin(interaction)
        seconds = parse_duration(self.value.value)
        self.service.db.set_config(interaction.guild.id, default_duration=seconds)
        await reply(interaction, embeds.success(f"Default duration: **{format_duration(seconds)}**."))

    async def on_error(self, interaction, error) -> None:
        await report_error(interaction, error)


class JailModal(discord.ui.Modal, title="Jail member"):
    """Used by the right-click “Jail member” action."""

    duration = discord.ui.TextInput(label="Duration (30m, 24h, 7d, permanent)", required=False,
                                    placeholder="Leave empty for the server default",
                                    max_length=30, custom_id="jail_duration")
    reason = discord.ui.TextInput(label="Reason", style=discord.TextStyle.paragraph,
                                  max_length=500, custom_id="jail_reason")

    def __init__(self, service, target: discord.Member) -> None:
        super().__init__()
        self.service = service
        self.target = target

    async def on_submit(self, interaction: discord.Interaction) -> None:
        require_staff(self.service, interaction)
        await run_jail(self.service, interaction, self.target, self.reason.value, self.duration.value)

    async def on_error(self, interaction, error) -> None:
        await report_error(interaction, error)


async def run_jail(service, interaction, target: discord.Member, reason: str, duration: str | None) -> None:
    config = service.db.get_config(interaction.guild.id)
    seconds = parse_duration(duration) if duration and duration.strip() else config.default_duration
    await interaction.response.defer(ephemeral=True, thinking=True)
    outcome = await service.jail(interaction.user, target, reason, seconds)
    embed = embeds.jailed(outcome.record, target)
    if outcome.notes:
        embed.add_field(name="Notes", value=embeds.clip("\n".join(outcome.notes), 1024), inline=False)
    await reply(interaction, embed)


class Pages(OwnedView):
    PER_PAGE = 6

    def __init__(self, owner_id: int, title: str, lines: list[str]) -> None:
        super().__init__(owner_id)
        self.title = title
        self.lines = lines
        self.page = 0
        self.last = max(0, (len(lines) - 1) // self.PER_PAGE)
        self._sync()

    def embed(self) -> discord.Embed:
        chunk = self.lines[self.page * self.PER_PAGE:(self.page + 1) * self.PER_PAGE]
        embed = embeds.notice(self.title, "\n\n".join(chunk) or "Nothing here yet.")
        embed.set_footer(text=f"Page {self.page + 1}/{self.last + 1} · {len(self.lines)} record(s)")
        return embed

    def _sync(self) -> None:
        self.previous.disabled = self.page == 0
        self.next.disabled = self.page >= self.last

    async def _go(self, interaction: discord.Interaction, step: int) -> None:
        self.page = min(max(self.page + step, 0), self.last)
        self._sync()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="◀ Previous", custom_id="page_previous")
    async def previous(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._go(interaction, -1)

    @discord.ui.button(label="Next ▶", custom_id="page_next")
    async def next(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._go(interaction, 1)


class ConfigView(OwnedView):
    def __init__(self, service, owner_id: int) -> None:
        super().__init__(owner_id)
        self.service = service

    @discord.ui.button(label="Staff role", emoji="🛡️", custom_id="config_staff")
    async def staff(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        require_admin(interaction)
        await reply(interaction, embeds.notice("Staff role", "Pick an existing role."),
                    view=StaffRoleView(self.service, interaction.user.id))

    @discord.ui.button(label="Default duration", emoji="⏱️", custom_id="config_duration")
    async def duration(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        require_admin(interaction)
        await interaction.response.send_modal(DurationModal(self.service))

    @discord.ui.button(label="Repair role & room", emoji="🔧", custom_id="config_repair")
    async def repair(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        require_admin(interaction)
        await run_repair(self.service, interaction)


async def run_repair(service, interaction: discord.Interaction) -> None:
    guild = interaction.guild
    if service.db.get_config(guild.id).staff_role_id is None:
        raise JailError("Run `/jail setup` first.")
    await interaction.response.defer(ephemeral=True, thinking=True)
    report = await service.ensure_resources(guild)
    for record in service.db.active_records(guild.id):
        if member := guild.get_member(record.user_id):
            await service.enforce(member)
    config = service.db.get_config(guild.id)
    text = f"<#{config.room_id}> and its permissions are in order."
    if report.created:
        text += "\nRecreated: " + ", ".join(report.created)
    if report.failed_channels:
        text += "\n⚠️ Couldn't restrict: " + ", ".join(report.failed_channels[:20])
    await reply(interaction, embeds.success(text))


__all__ = [
    "ConfigView", "DurationModal", "JailModal", "Pages", "SetupView", "StaffRoleView",
    "reply", "report_error", "require_admin", "require_staff", "is_staff", "run_jail",
    "run_repair", "save_staff_role",
]
