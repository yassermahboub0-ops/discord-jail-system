"""Slash commands.

Discord doesn't allow a command group to be run by itself, so the configuration
overview is `/jail config show`.
"""

from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from .. import embeds, resources, views
from ..duration import format_duration, parse_duration
from ..errors import JailError
from ..permissions import missing_bot_permissions
from ..service import JailService
from ..views import reply, require_admin, require_staff

DURATION_CHOICES = ["10m", "1h", "6h", "12h", "24h", "3d", "7d", "30d", "permanent"]


async def duration_autocomplete(_: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    typed = current.strip().lower()
    values = [v for v in DURATION_CHOICES if typed in v]
    if typed and typed not in values:
        values.insert(0, typed[:50])
    return [app_commands.Choice(name=v, value=v) for v in values[:25]]


@app_commands.guild_only()
class JailCommands(commands.GroupCog, group_name="jail", group_description="Jail system"):
    config = app_commands.Group(name="config", description="Configure the jail system")

    def __init__(self, bot: commands.Bot, service: JailService) -> None:
        super().__init__()
        self.bot = bot
        self.service = service
        self.db = service.db
        self.extra_commands = [
            app_commands.guild_only(app_commands.Command(
                name="unjail", description="Release a jailed member", callback=self.unjail)),
            app_commands.guild_only(app_commands.Command(
                name="jailtime", description="Check remaining jail time", callback=self.jailtime)),
            app_commands.guild_only(app_commands.Command(
                name="jailinfo", description="View a member's jail information", callback=self.jailinfo)),
            app_commands.guild_only(app_commands.ContextMenu(name="Jail member", callback=self.jail_menu)),
        ]

    async def cog_load(self) -> None:
        for command in self.extra_commands:
            self.bot.tree.add_command(command)

    async def cog_unload(self) -> None:
        for command in self.extra_commands:
            kind = (discord.AppCommandType.user if isinstance(command, app_commands.ContextMenu)
                    else discord.AppCommandType.chat_input)
            self.bot.tree.remove_command(command.name, type=kind)

    async def cog_app_command_error(self, interaction, error) -> None:
        await views.report_error(interaction, getattr(error, "original", error))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.guild is not None

    # -- moderation --------------------------------------------------------------
    @app_commands.command(name="setup", description="Set up the jail system (administrators)")
    async def setup_command(self, interaction: discord.Interaction) -> None:
        require_admin(interaction)
        missing = missing_bot_permissions(interaction.guild)
        if missing:
            raise JailError("Give my role these permissions first: " + ", ".join(missing))
        embed = embeds.notice(
            "🔧 Jail setup",
            f"**Choose your existing staff role below.** I will not create or change it.\n\n"
            f"I'll then create (or reuse):\n• the role **{resources.ROLE_NAME}**\n"
            f"• the category **{resources.CATEGORY_NAME}**\n• the channel **{resources.ROOM_NAME}**\n\n"
            "Every other channel gets one entry that hides it from the jail role. "
            "Your other permissions stay as they are.")
        await reply(interaction, embed, view=views.SetupView(self.service, interaction.user.id))

    @app_commands.command(name="member", description="Jail a member")
    @app_commands.describe(user="Member to jail", reason="Why they're being jailed",
                           duration="30m, 24h, 7d, permanent… (empty = server default)")
    @app_commands.autocomplete(duration=duration_autocomplete)
    async def member(self, interaction: discord.Interaction, user: discord.Member,
                     reason: app_commands.Range[str, 1, 500], duration: str | None = None) -> None:
        require_staff(self.service, interaction)
        if not isinstance(user, discord.Member):
            raise JailError("That user isn't in this server.")
        await views.run_jail(self.service, interaction, user, reason, duration)

    async def jail_menu(self, interaction: discord.Interaction, user: discord.Member) -> None:
        try:
            require_staff(self.service, interaction)
            if not isinstance(user, discord.Member):
                raise JailError("That user isn't in this server.")
            await interaction.response.send_modal(views.JailModal(self.service, user))
        except Exception as exc:  # context menus don't reach the cog error handler
            await views.report_error(interaction, exc)

    @app_commands.describe(user="Member to release")
    async def unjail(self, interaction: discord.Interaction, user: discord.User) -> None:
        try:
            require_staff(self.service, interaction)
            await interaction.response.defer(ephemeral=True, thinking=True)
            outcome = await self.service.release(interaction.guild, user.id, interaction.user)
            embed = embeds.released(outcome.record, user, interaction.user.id, expired=False)
            if outcome.notes:
                embed.add_field(name="Notes", value=embeds.clip("\n".join(outcome.notes), 1024), inline=False)
            await reply(interaction, embed)
        except Exception as exc:
            await views.report_error(interaction, exc)

    # -- information ---------------------------------------------------------------
    @app_commands.describe(user="Member to check (empty = yourself)")
    async def jailtime(self, interaction: discord.Interaction, user: discord.User | None = None) -> None:
        try:
            target = user or interaction.user
            record = self.db.active_record(interaction.guild.id, target.id)
            # A jailed member may check their own sentence; everything else is staff only.
            if not (target.id == interaction.user.id and record):
                require_staff(self.service, interaction)
            if record is None:
                raise JailError(f"{target.mention} isn't jailed.")
            text = f"{target.mention}\nRemaining: **{embeds.remaining(record)}**"
            if record.expires_at:
                text += f"\nEnds {embeds.when(record.expires_at)}"
            await reply(interaction, embeds.notice("⏳ Time remaining", text, embeds.AMBER))
        except Exception as exc:
            await views.report_error(interaction, exc)

    @app_commands.describe(user="Member to look up")
    async def jailinfo(self, interaction: discord.Interaction, user: discord.User) -> None:
        try:
            require_staff(self.service, interaction)
            record = self.db.active_record(interaction.guild.id, user.id)
            past = [r for r in self.db.history(interaction.guild.id, user.id, limit=1000) if not r.active]
            if record is None:
                raise JailError(f"{user.mention} isn't jailed. Previous jails: {len(past)} "
                                "(see `/jail history`).")
            await reply(interaction, embeds.info(record, user, len(past)))
        except Exception as exc:
            await views.report_error(interaction, exc)

    async def _pages(self, interaction, title: str, lines: list[str]) -> None:
        pages = views.Pages(interaction.user.id, title, lines)
        await reply(interaction, pages.embed(), view=pages)

    @app_commands.command(name="list", description="Show currently jailed members")
    async def list_jailed(self, interaction: discord.Interaction) -> None:
        require_staff(self.service, interaction)
        records = self.db.active_records(interaction.guild.id)
        await self._pages(interaction, "🔒 Jailed members", [embeds.list_line(r) for r in records])

    @app_commands.command(name="history", description="View previous jail records")
    @app_commands.describe(user="Only show this member")
    async def history(self, interaction: discord.Interaction, user: discord.User | None = None) -> None:
        require_staff(self.service, interaction)
        records = self.db.history(interaction.guild.id, user.id if user else None)
        await self._pages(interaction, "📚 Jail history", [embeds.history_line(r) for r in records])

    # -- jail room -----------------------------------------------------------------
    def _room(self, guild: discord.Guild) -> discord.TextChannel:
        config = self.db.get_config(guild.id)
        room = guild.get_channel(config.room_id) if config.room_id else None
        if room is None:
            raise JailError("There's no Jail Room. An administrator can run `/jail room-reset`.")
        return room

    def _room_embed(self, guild: discord.Guild) -> discord.Embed:
        room = self._room(guild)
        config = self.db.get_config(guild.id)
        embed = embeds.notice("🔐 Jail Room", room.mention)
        embed.add_field(name="State", value="🔒 Locked" if config.room_locked else "🔓 Open")
        embed.add_field(name="Currently jailed", value=str(len(self.db.active_records(guild.id))))
        return embed

    @app_commands.command(name="room", description="View the Jail Room")
    async def room(self, interaction: discord.Interaction) -> None:
        require_staff(self.service, interaction)
        await reply(interaction, self._room_embed(interaction.guild))

    @app_commands.command(name="room-reset", description="Repair or recreate the Jail Room (administrators)")
    async def room_reset(self, interaction: discord.Interaction) -> None:
        require_admin(interaction)
        await views.run_repair(self.service, interaction)

    async def _set_locked(self, interaction: discord.Interaction, locked: bool) -> None:
        require_staff(self.service, interaction)
        guild = interaction.guild
        room = self._room(guild)
        role = self.service.jail_role(guild)
        await interaction.response.defer(ephemeral=True, thinking=True)
        overwrite = room.overwrites_for(role)
        overwrite.send_messages = not locked
        overwrite.add_reactions = not locked
        await room.set_permissions(role, overwrite=overwrite, reason=f"Jail room lock by {interaction.user}")
        self.db.set_config(guild.id, room_locked=int(locked))
        word = "locked 🔒" if locked else "unlocked 🔓"
        await reply(interaction, embeds.success(f"Jail Room {word}."))

    @app_commands.command(name="room-lock", description="Stop jailed members talking in the Jail Room")
    async def room_lock(self, interaction: discord.Interaction) -> None:
        await self._set_locked(interaction, True)

    @app_commands.command(name="room-unlock", description="Let jailed members talk again")
    async def room_unlock(self, interaction: discord.Interaction) -> None:
        await self._set_locked(interaction, False)

    # -- configuration -----------------------------------------------------------
    @config.command(name="show", description="Display configuration options")
    async def config_show(self, interaction: discord.Interaction) -> None:
        require_admin(interaction)
        cfg = self.db.get_config(interaction.guild.id)
        embed = embeds.notice("⚙️ Jail configuration", "Use the buttons or `/jail config …` to change things.")
        embed.add_field(name="Staff role", value=f"<@&{cfg.staff_role_id}>" if cfg.staff_role_id else "Not set")
        embed.add_field(name="Jail role", value=f"<@&{cfg.jail_role_id}>" if cfg.jail_role_id else "Not set")
        embed.add_field(name="Default duration", value=format_duration(cfg.default_duration))
        embed.add_field(name="Jail Room", value=f"<#{cfg.room_id}>" if cfg.room_id else "Not set")
        embed.add_field(name="Log channel", value=f"<#{cfg.log_channel_id}>" if cfg.log_channel_id else "None")
        await reply(interaction, embed, view=views.ConfigView(self.service, interaction.user.id))

    @config.command(name="staff-role", description="Select an existing staff role")
    @app_commands.describe(role="Existing role (leave empty for a dropdown)")
    async def config_staff(self, interaction: discord.Interaction, role: discord.Role | None = None) -> None:
        require_admin(interaction)
        if role is None:
            await reply(interaction, embeds.notice("Staff role", "Pick an existing role."),
                        view=views.StaffRoleView(self.service, interaction.user.id))
        else:
            await views.save_staff_role(self.service, interaction, role)

    @config.command(name="jail-role", description="View or change the jail role")
    @app_commands.describe(role="Role to use as the jail role (its permissions will be cleared)")
    async def config_jail_role(self, interaction: discord.Interaction, role: discord.Role | None = None) -> None:
        require_admin(interaction)
        guild = interaction.guild
        cfg = self.db.get_config(guild.id)
        if role is None:
            current = f"<@&{cfg.jail_role_id}>" if cfg.jail_role_id else "Not set"
            await reply(interaction, embeds.notice("Jail role", f"Current jail role: {current}"))
            return
        if cfg.staff_role_id is None:
            raise JailError("Run `/jail setup` first.")
        resources.check_jail_role(role, cfg)
        if role.id != cfg.jail_role_id:
            if self.db.active_records(guild.id):
                raise JailError("Release all jailed members before changing the jail role.")
            if role.members:
                raise JailError("Pick a role nobody has. Its members would be locked out.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        self.db.set_config(guild.id, jail_role_id=role.id)
        await self.service.ensure_resources(guild)
        await reply(interaction, embeds.success(f"Jail role is now {role.mention}."))

    @config.command(name="duration", description="Set the default jail duration")
    @app_commands.describe(value="30m, 24h, 7d, permanent (leave empty for a form)")
    async def config_duration(self, interaction: discord.Interaction, value: str | None = None) -> None:
        require_admin(interaction)
        if value is None:
            await interaction.response.send_modal(views.DurationModal(self.service))
            return
        seconds = parse_duration(value)
        self.db.set_config(interaction.guild.id, default_duration=seconds)
        await reply(interaction, embeds.success(f"Default duration: **{format_duration(seconds)}**."))

    @config.command(name="room", description="Manage the Jail Room")
    async def config_room(self, interaction: discord.Interaction) -> None:
        require_admin(interaction)
        await reply(interaction, self._room_embed(interaction.guild),
                    view=views.ConfigView(self.service, interaction.user.id))

    @config.command(name="log-channel", description="Staff channel for jail notifications (empty = none)")
    async def config_log(self, interaction: discord.Interaction,
                         channel: discord.TextChannel | None = None) -> None:
        require_admin(interaction)
        if channel is not None:
            perms = channel.permissions_for(interaction.guild.me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                raise JailError("I need View Channel, Send Messages and Embed Links there.")
        self.db.set_config(interaction.guild.id, log_channel_id=channel.id if channel else None)
        text = f"Staff notifications go to {channel.mention}." if channel else "Log channel cleared."
        await reply(interaction, embeds.success(text))

    @config.command(name="permissions", description="Review the permission configuration")
    async def config_permissions(self, interaction: discord.Interaction) -> None:
        require_admin(interaction)
        guild = interaction.guild
        cfg = self.db.get_config(guild.id)
        problems = []
        missing = missing_bot_permissions(guild)
        if missing:
            problems.append("I'm missing: " + ", ".join(missing))
        role = guild.get_role(cfg.jail_role_id) if cfg.jail_role_id else None
        staff = guild.get_role(cfg.staff_role_id) if cfg.staff_role_id else None
        room = guild.get_channel(cfg.room_id) if cfg.room_id else None
        if not staff:
            problems.append("The staff role isn't set or was deleted.")
        if not room:
            problems.append("The Jail Room is missing. Run `/jail room-reset`.")
        if not role:
            problems.append("The jail role is missing. Run `/jail room-reset`.")
        else:
            if role >= guild.me.top_role:
                problems.append("The jail role is above my role.")
            if role.permissions.value:
                problems.append("The jail role has server permissions. Run `/jail room-reset`.")
            visible = [c.name for c in guild.channels if not resources.is_jail_channel(c, cfg)
                       and c.overwrites_for(role).view_channel is not False]
            if visible:
                problems.append("No jail restriction on: " + ", ".join(visible[:20])
                                + " (give my role View Channel there, then `/jail room-reset`)")
        above = [r.name for r in guild.roles if not r.is_default() and not r.managed and r >= guild.me.top_role]
        embed = embeds.notice("🛡️ Permission review",
                              "\n".join(f"⚠️ {p}" for p in problems) or "✅ Everything looks correct.",
                              embeds.AMBER if problems else embeds.GREEN)
        if above:
            embed.add_field(name="Members with these roles can't be jailed (they're above me)",
                            value=embeds.clip(", ".join(above), 1024), inline=False)
        embed.add_field(name="Who can moderate", inline=False,
                        value=(staff.mention if staff else "No staff role") + " and administrators")
        await reply(interaction, embed)
