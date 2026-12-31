"""End-to-end tests: real discord.py + real SQLite, simulated Discord."""

import asyncio
import functools
import sqlite3
import time
from types import SimpleNamespace

import discord
import pytest

from fake_discord import Client, World
from jailbot.duration import DurationError, format_duration, parse_duration


def build_world():
    w = World()
    g = w.guild()
    r = SimpleNamespace(
        admin=w.role(g, "Admin", 40, administrator=True),
        booster=w.role(g, "Booster", 8, managed=True),
        mod=w.role(g, "My Moderators", 20),
        vip=w.role(g, "VIP", 10),
        member=w.role(g, "Member", 5),
        event=w.role(g, "Event", 4),
    )
    u = SimpleNamespace(
        owner=g["owner"],
        admin=w.member(g, roles=[r.admin], name="admin"),
        mod=w.member(g, roles=[r.mod], name="mod"),
        mod2=w.member(g, roles=[r.mod], name="mod2"),
        alice=w.member(g, roles=[r.member, r.vip], name="alice"),
        bob=w.member(g, roles=[r.member, r.booster], name="bob"),
        carol=w.member(g, roles=[r.member], name="carol"),
    )
    public = w.channel(g, "Public", kind=4)
    c = SimpleNamespace(
        general=w.channel(g, "general", parent=public),
        vip=w.channel(g, "vip-lounge", overwrites=[
            w.overwrite(g["id"], deny={"view_channel": True}),
            w.overwrite(r.vip, allow={"view_channel": True}),
            w.overwrite(int(w.bot_user["id"]), kind=1, allow={"view_channel": True})]),
        staff=w.channel(g, "staff-only", overwrites=[
            w.overwrite(g["id"], deny={"view_channel": True}),
            w.overwrite(r.mod, allow={"view_channel": True}),
            w.overwrite(int(w.bot_user["id"]), kind=1, allow={"view_channel": True})]),
        boost=w.channel(g, "booster-chat", overwrites=[
            w.overwrite(g["id"], deny={"view_channel": True}),
            w.overwrite(r.booster, allow={"view_channel": True}),
            w.overwrite(int(w.bot_user["id"]), kind=1, allow={"view_channel": True})]),
        voice=w.channel(g, "Voice", kind=2, parent=public),
    )
    return w, g, r, u, c


def scenario(fn):
    """Run an async test with a fresh server and a temporary database."""
    @functools.wraps(fn)
    def wrapper(tmp_path):
        async def run():
            w, g, r, u, c = build_world()
            client = await Client(w, str(tmp_path / "jail.db")).start()
            env = SimpleNamespace(w=w, g=g, r=r, u=u, c=c, bot=client, path=str(tmp_path / "jail.db"))
            try:
                await fn(env)
                assert not env.bot.errors, env.bot.errors
            finally:
                await env.bot.stop()
        asyncio.run(run())
    del wrapper.__wrapped__
    return wrapper


async def setup(e):
    await e.bot.command(e.g, e.u.admin, "jail setup")
    reply = await e.bot.select_role(e.g, e.u.admin, "jail_setup_role", e.r.mod)
    assert "Jail system ready" in reply.text, reply.text
    config = e.bot.service.db.get_config(e.g["id"])
    e.jail_role, e.room, e.category = config.jail_role_id, config.room_id, config.category_id
    return reply


async def jail(e, user, duration="1h", reason="Breaking rules", by=None):
    reply = await e.bot.command(e.g, by or e.u.mod, "jail member", user=user, duration=duration, reason=reason)
    assert "Member jailed" in reply.text, reply.text
    return reply


def expire(e, user):
    e.bot.service.db.conn.execute("UPDATE jail_records SET expires_at=? WHERE user_id=? AND active=1",
                                  (int(time.time()) - 1, user))


def record(e, user):
    return e.bot.service.db.active_record(e.g["id"], user)


def test_durations():
    assert parse_duration("24h") == 86400
    assert parse_duration("1w 2d") == 9 * 86400
    assert parse_duration("Permanent") == 0
    assert format_duration(90061) == "1d 1h 1m 1s"
    assert format_duration(0) == "Permanent"
    for bad in ("", "abc", "10", "5s", "400d", "-1h", "1h30", "99999999999999d"):
        with pytest.raises(DurationError):
            parse_duration(bad)


@scenario
async def test_setup_creates_everything_once_and_leaves_staff_role_alone(e):
    staff_before = dict(e.g["roles"][e.r.mod])
    role_count = len(e.g["roles"])
    general_before = [dict(o) for o in e.g["channels"][e.c.vip]["permission_overwrites"]]

    first = await e.bot.command(e.g, e.u.admin, "jail setup")
    assert first.ephemeral and first.components[0]["type"] == 6   # a role dropdown
    assert len(e.g["roles"]) == role_count                        # nothing created before choosing
    await setup(e)

    assert e.g["roles"][e.r.mod] == staff_before
    assert len(e.g["roles"]) == role_count + 1
    assert e.g["roles"][e.jail_role]["name"] == "🔒 Jailed"
    assert e.g["roles"][e.jail_role]["permissions"] == "0"
    assert e.g["channels"][e.category]["name"] == "🔒 JAIL SYSTEM"
    assert e.g["channels"][e.room]["name"] == "🔐・jail-room"
    assert e.g["channels"][e.room]["parent_id"] == str(e.category)
    # Unrelated entries are untouched; only the jail role's entry was added.
    after = e.g["channels"][e.c.vip]["permission_overwrites"]
    assert [o for o in after if o["id"] != str(e.jail_role)] == general_before

    channels = len(e.g["channels"])
    again = await setup(e)
    assert "Already existed" in again.text
    assert len(e.g["channels"]) == channels and len(e.g["roles"]) == role_count + 1


@scenario
async def test_setup_reuses_resources_after_database_loss(e):
    await setup(e)
    counts = len(e.g["roles"]), len(e.g["channels"])
    e.bot.service.db.conn.execute("DELETE FROM guild_config")
    await setup(e)
    assert (len(e.g["roles"]), len(e.g["channels"])) == counts


@scenario
async def test_setup_refusals(e):
    reply = await e.bot.command(e.g, e.u.mod, "jail setup")
    assert "administrators" in reply.text
    await e.bot.command(e.g, e.u.admin, "jail setup")
    for role in (e.r.booster, e.g["id"]):
        reply = await e.bot.select_role(e.g, e.u.admin, "jail_setup_role", role)
        assert "Can't do that" in reply.text
    reply = await e.bot.select_role(e.g, e.u.mod, "jail_setup_role", e.r.mod)
    assert "someone else" in reply.text
    assert e.bot.service.db.get_config(e.g["id"]).staff_role_id is None
    reply = await e.bot.command(e.g, e.u.admin, "jail member", user=e.u.alice, reason="x")
    assert "/jail setup" in reply.text


@scenario
async def test_setup_reports_missing_bot_permissions(e):
    e.g["roles"][e.g["bot_role"]]["permissions"] = "0"
    e.bot.state.parse_guild_role_update({"guild_id": str(e.g["id"]), "role": e.g["roles"][e.g["bot_role"]]})
    reply = await e.bot.command(e.g, e.u.admin, "jail setup")
    assert "Manage Roles" in reply.text and not reply.components


@scenario
async def test_jail_restricts_and_unjail_restores(e):
    await setup(e)
    assert e.bot.can(e.g, e.u.alice, e.c.vip) and not e.bot.can(e.g, e.u.alice, e.room)
    reply = await jail(e, e.u.alice, "24h")
    assert reply.ephemeral and "1d" in reply.text
    assert e.bot.roles(e.g, e.u.alice) == {e.jail_role}
    for channel in (e.c.general, e.c.vip, e.c.staff, e.c.boost, e.c.voice):
        assert not e.bot.can(e.g, e.u.alice, channel)
    assert e.bot.can(e.g, e.u.alice, e.room)
    assert e.bot.can(e.g, e.u.alice, e.room, "send_messages")
    for denied in ("manage_channels", "manage_messages", "manage_roles"):
        assert not e.bot.can(e.g, e.u.alice, e.room, denied)
    assert not e.bot.can(e.g, e.u.carol, e.room)
    assert e.bot.can(e.g, e.u.mod, e.room, "manage_messages") and e.bot.can(e.g, e.u.admin, e.room)
    assert any(m["dm_user"] == e.u.alice for m in e.w.messages)
    assert any(m["channel"] == e.room for m in e.w.messages)

    await e.bot.give_role(e.g, e.u.alice, e.r.event)          # granted during the sentence
    assert not e.bot.can(e.g, e.u.alice, e.c.general)
    reply = await e.bot.command(e.g, e.u.mod, "unjail", user=e.u.alice)
    assert "Member released" in reply.text and "Breaking rules" in reply.text
    assert e.bot.roles(e.g, e.u.alice) == {e.r.member, e.r.vip, e.r.event}
    assert e.bot.can(e.g, e.u.alice, e.c.vip) and not e.bot.can(e.g, e.u.alice, e.room)
    assert record(e, e.u.alice) is None


@scenario
async def test_kept_managed_role_cannot_leak_access(e):
    await setup(e)
    before = [dict(o) for o in e.g["channels"][e.c.boost]["permission_overwrites"]]
    reply = await jail(e, e.u.bob)
    assert "Booster" in reply.text                            # told it was kept
    assert e.bot.roles(e.g, e.u.bob) == {e.jail_role, e.r.booster}
    assert not e.bot.can(e.g, e.u.bob, e.c.boost)
    await e.bot.command(e.g, e.u.mod, "unjail", user=e.u.bob)
    assert e.g["channels"][e.c.boost]["permission_overwrites"] == before
    assert e.bot.can(e.g, e.u.bob, e.c.boost)


@scenario
async def test_existing_member_overwrite_is_restored(e):
    e.g["channels"][e.c.vip]["permission_overwrites"].append(
        e.w.overwrite(e.u.carol, kind=1, allow={"view_channel": True}))
    e.bot.http.emit_channel(e.g["channels"][e.c.vip])
    await setup(e)
    await jail(e, e.u.carol)
    assert not e.bot.can(e.g, e.u.carol, e.c.vip)
    await e.bot.command(e.g, e.u.mod, "unjail", user=e.u.carol)
    assert e.bot.can(e.g, e.u.carol, e.c.vip)


@scenario
async def test_private_channel_the_bot_cannot_see_is_reported(e):
    secret = await e.bot.create_channel(e.g, "secret", overwrites=[
        e.w.overwrite(e.g["id"], deny={"view_channel": True}),
        e.w.overwrite(e.r.vip, allow={"view_channel": True}),
        e.w.overwrite(e.u.carol, kind=1, allow={"view_channel": True})])
    reply = await setup(e)
    assert "secret" in reply.text and "View Channel" in reply.text
    await jail(e, e.u.alice)                                  # loses VIP, so loses access
    assert not e.bot.can(e.g, e.u.alice, secret)
    reply = await jail(e, e.u.carol)                          # personal access: must warn staff
    assert "couldn't hide" in reply.text and "secret" in reply.text
    reply = await e.bot.command(e.g, e.u.admin, "jail config permissions")
    assert "secret" in reply.text


@scenario
async def test_concurrent_expiry_releases_once(e):
    await setup(e)
    await jail(e, e.u.alice, "1m")
    expire(e, e.u.alice)
    await asyncio.gather(e.bot.service.process_due(), e.bot.service.process_due())
    assert record(e, e.u.alice) is None
    assert not any("Automatic release failed" in str(m) for m in e.w.messages)


@scenario
async def test_who_cannot_be_jailed_or_moderate(e):
    await setup(e)
    cases = [(e.u.mod, e.u.mod, "yourself"), (e.u.mod, e.u.owner, "owner"),
             (e.u.mod, e.u.mod2, "equal to or above yours"), (e.u.mod, e.u.admin, "above yours"),
             (e.u.admin, int(e.w.bot_user["id"]), "myself")]
    for actor, target, expected in cases:
        reply = await e.bot.command(e.g, actor, "jail member", user=target, reason="x")
        assert expected in reply.text, (expected, reply.text)
    high = e.w.role(e.g, "Higher than bot", 60)
    e.bot.state.parse_guild_role_create({"guild_id": str(e.g["id"]), "role": e.g["roles"][high]})
    await e.bot.give_role(e.g, e.u.carol, high)
    reply = await e.bot.command(e.g, e.u.owner, "jail member", user=e.u.carol, reason="x")
    assert "above mine" in reply.text

    for path, options in [("jail member", dict(user=e.u.bob, reason="x")), ("unjail", dict(user=e.u.bob)),
                          ("jail list", {}), ("jail history", {}), ("jailinfo", dict(user=e.u.bob)),
                          ("jailtime", dict(user=e.u.bob)), ("jail room", {}), ("jail room-lock", {}),
                          ("jail room-unlock", {}), ("jail room-reset", {}), ("jail config show", {}),
                          ("jail config staff-role", {}), ("jail config jail-role", {}),
                          ("jail config duration", {}), ("jail config room", {}),
                          ("jail config log-channel", {}), ("jail config permissions", {})]:
        reply = await e.bot.command(e.g, e.u.alice, path, **options)
        assert "Can't do that" in reply.text, (path, reply.text)
    reply = await e.bot.context_menu(e.g, e.u.alice, "Jail member", e.u.bob)
    assert "Can't do that" in reply.text and not reply.modal
    assert not e.bot.service.db.active_records(e.g["id"])


@scenario
async def test_duplicates_and_validation(e):
    await setup(e)
    await jail(e, e.u.alice)
    reply = await e.bot.command(e.g, e.u.mod, "jail member", user=e.u.alice, reason="again")
    assert "already jailed" in reply.text
    assert record(e, e.u.alice).original_roles and len(e.bot.service.db.history(e.g["id"])) == 1
    with pytest.raises(sqlite3.IntegrityError):
        e.bot.service.db.create_record(e.g["id"], e.u.alice, 1, "x", [], 60)
    reply = await e.bot.command(e.g, e.u.mod, "jail member", user=e.u.carol, reason="x", duration="soon")
    assert "duration like" in reply.text
    reply = await e.bot.command(e.g, e.u.mod, "jail member", user=e.u.carol, reason="   ")
    assert "reason is required" in reply.text
    reply = await e.bot.command(e.g, e.u.mod, "unjail", user=e.u.carol)
    assert "isn't jailed" in reply.text


@scenario
async def test_info_time_list_history(e):
    await setup(e)
    await jail(e, e.u.alice, "2h", "Spam")
    await jail(e, e.u.carol, "permanent", "Raiding")
    assert "Spam" in (await e.bot.command(e.g, e.u.mod, "jailinfo", user=e.u.alice)).text
    assert "Remaining: **" in (await e.bot.command(e.g, e.u.mod, "jailtime", user=e.u.alice)).text
    assert "Permanent" in (await e.bot.command(e.g, e.u.mod, "jailtime", user=e.u.carol)).text
    assert "Remaining" in (await e.bot.command(e.g, e.u.alice, "jailtime")).text   # own sentence
    assert "Can't do that" in (await e.bot.command(e.g, e.u.alice, "jailtime", user=e.u.carol)).text
    listing = await e.bot.command(e.g, e.u.mod, "jail list")
    assert "Spam" in listing.text and "Raiding" in listing.text
    await e.bot.command(e.g, e.u.mod, "unjail", user=e.u.alice)
    history = await e.bot.command(e.g, e.u.mod, "jail history", user=e.u.alice)
    assert "released by" in history.text and "Raiding" not in history.text
    assert "Previous jails: 1" in (await e.bot.command(e.g, e.u.mod, "jailinfo", user=e.u.alice)).text


@scenario
async def test_pagination(e):
    await setup(e)
    db = e.bot.service.db
    for n in range(8):
        db.create_record(e.g["id"], 9000 + n, e.u.mod, f"reason {n}", [], 0)
    first = await e.bot.command(e.g, e.u.mod, "jail list")
    assert "Page 1/2" in first.embeds[0]["footer"]["text"]
    second = await e.bot.click(e.g, e.u.mod, "page_next")
    assert "Page 2/2" in second.embeds[0]["footer"]["text"] and "reason 7" in second.text


@scenario
async def test_automatic_expiry(e):
    await setup(e)
    await e.bot.command(e.g, e.u.admin, "jail config log-channel", channel=e.c.general)
    await jail(e, e.u.alice, "1m")
    await e.bot.service.process_due()
    assert record(e, e.u.alice)                               # not due yet
    expire(e, e.u.alice)
    e.w.messages.clear()
    await e.bot.service.process_due()
    await e.bot.settle()
    assert record(e, e.u.alice) is None
    assert e.bot.roles(e.g, e.u.alice) == {e.r.member, e.r.vip}
    assert e.bot.service.db.history(e.g["id"])[0].release_type == "expired"
    assert any(m["dm_user"] == e.u.alice and "ended" in m["content"] for m in e.w.messages)
    assert any(m["channel"] == e.c.general for m in e.w.messages)


@scenario
async def test_timer_loop_releases_by_itself(e):
    await setup(e)
    await jail(e, e.u.alice, "1m")
    expire(e, e.u.alice)
    loop = e.bot.bot.get_cog("JailEvents").expiry_loop
    e.bot.bot._ready.set()                                    # lets the real loop start
    for _ in range(100):
        await asyncio.sleep(0.02)
        if record(e, e.u.alice) is None:
            break
    assert loop.is_running() and record(e, e.u.alice) is None


@scenario
async def test_restart_recovers_and_releases(e):
    await setup(e)
    await jail(e, e.u.alice, "1h")
    await jail(e, e.u.carol, "1h")
    await jail(e, e.u.bob, "permanent")
    await e.bot.stop()

    # While offline: one sentence runs out, someone strips a jail role, a channel appears.
    with sqlite3.connect(e.path) as db:
        db.execute("UPDATE jail_records SET expires_at=1 WHERE user_id=?", (e.u.alice,))
    e.g["members"][e.u.carol]["roles"] = []
    new_channel = e.w.channel(e.g, "made-while-offline")

    e.bot = await Client(e.w, e.path).start()
    assert e.bot.service.db.get_config(e.g["id"]).staff_role_id == e.r.mod
    await e.bot.ready()
    assert record(e, e.u.alice) is None
    assert e.bot.roles(e.g, e.u.alice) == {e.r.member, e.r.vip}
    assert e.bot.roles(e.g, e.u.carol) == {e.jail_role}
    assert not e.bot.can(e.g, e.u.carol, new_channel)
    assert record(e, e.u.bob).expires_at is None
    assert record(e, e.u.carol).original_roles == [e.r.member]


@scenario
async def test_leave_and_rejoin(e):
    await setup(e)
    await jail(e, e.u.alice)
    await e.bot.leave(e.g, e.u.alice)
    await e.bot.join(e.g, e.u.alice)
    assert e.bot.roles(e.g, e.u.alice) == {e.jail_role}

    await e.bot.leave(e.g, e.u.alice)
    expire(e, e.u.alice)
    await e.bot.service.process_due()
    assert record(e, e.u.alice) is None
    await e.bot.join(e.g, e.u.alice)
    assert e.bot.roles(e.g, e.u.alice) == {e.r.member, e.r.vip}
    assert not e.bot.service.db.pending_restores(e.g["id"])


@scenario
async def test_rejail_while_restore_is_pending_keeps_roles(e):
    await setup(e)
    await jail(e, e.u.alice)
    await e.bot.leave(e.g, e.u.alice)
    await e.bot.command(e.g, e.u.mod, "unjail", user=e.u.alice)
    # Back in the server, but the join event was missed, so nothing was restored yet.
    e.w.member(e.g, e.u.alice)
    e.bot.state._get_guild(e.g["id"])._add_member(
        discord.Member(data=e.g["members"][e.u.alice], guild=e.bot.guild(e.g), state=e.bot.state))
    await jail(e, e.u.alice)
    assert set(record(e, e.u.alice).original_roles) == {e.r.member, e.r.vip}


@scenario
async def test_removed_jail_role_is_reapplied(e):
    await setup(e)
    await jail(e, e.u.alice)
    await e.bot.take_role(e.g, e.u.alice, e.jail_role)
    assert e.jail_role in e.bot.roles(e.g, e.u.alice)


@scenario
async def test_new_channels_are_hidden(e):
    await setup(e)
    await jail(e, e.u.alice)
    new = await e.bot.create_channel(e.g, "brand-new")
    assert not e.bot.can(e.g, e.u.alice, new) and e.bot.can(e.g, e.u.carol, new)


@scenario
async def test_room_commands_and_reset(e):
    await setup(e)
    await jail(e, e.u.alice)
    assert "Open" in (await e.bot.command(e.g, e.u.mod, "jail room")).text
    await e.bot.command(e.g, e.u.mod, "jail room-lock")
    assert not e.bot.can(e.g, e.u.alice, e.room, "send_messages") and e.bot.can(e.g, e.u.alice, e.room)
    assert e.bot.can(e.g, e.u.mod, e.room, "send_messages")
    await e.bot.command(e.g, e.u.admin, "jail room-reset")
    assert not e.bot.can(e.g, e.u.alice, e.room, "send_messages")   # lock survives a repair
    await e.bot.command(e.g, e.u.mod, "jail room-unlock")
    assert e.bot.can(e.g, e.u.alice, e.room, "send_messages")

    e.bot.delete_channel(e.g, e.room)
    assert "no Jail Room" in (await e.bot.command(e.g, e.u.mod, "jail room")).text
    reply = await e.bot.command(e.g, e.u.admin, "jail room-reset")
    assert "Recreated" in reply.text
    e.room = e.bot.service.db.get_config(e.g["id"]).room_id
    assert e.bot.can(e.g, e.u.alice, e.room, "send_messages") and not e.bot.can(e.g, e.u.carol, e.room)


@scenario
async def test_deleted_roles_are_handled(e):
    await setup(e)
    await jail(e, e.u.alice)
    e.bot.delete_role(e.g, e.r.vip)
    reply = await e.bot.command(e.g, e.u.mod, "unjail", user=e.u.alice)
    assert "deleted role" in reply.text and e.bot.roles(e.g, e.u.alice) == {e.r.member}

    await jail(e, e.u.carol)
    e.bot.delete_role(e.g, e.jail_role)
    reply = await e.bot.command(e.g, e.u.mod, "jail member", user=e.u.bob, reason="x")
    assert "/jail setup" in reply.text
    await e.bot.command(e.g, e.u.admin, "jail room-reset")
    new_role = e.bot.service.db.get_config(e.g["id"]).jail_role_id
    assert new_role != e.jail_role and new_role in e.bot.roles(e.g, e.u.carol)


@scenario
async def test_failed_release_keeps_the_record(e):
    await setup(e)
    await jail(e, e.u.alice)
    good = e.g["roles"][e.g["bot_role"]]["permissions"]
    for value in ("0",):
        e.g["roles"][e.g["bot_role"]]["permissions"] = value
        e.bot.state.parse_guild_role_update({"guild_id": str(e.g["id"]), "role": e.g["roles"][e.g["bot_role"]]})
    expire(e, e.u.alice)
    await e.bot.service.process_due()
    assert record(e, e.u.alice).retry_at > time.time()
    reply = await e.bot.command(e.g, e.u.mod, "unjail", user=e.u.alice)
    assert "Manage Roles" in reply.text and record(e, e.u.alice)
    e.g["roles"][e.g["bot_role"]]["permissions"] = good
    e.bot.state.parse_guild_role_update({"guild_id": str(e.g["id"]), "role": e.g["roles"][e.g["bot_role"]]})
    e.bot.service.db.conn.execute("UPDATE jail_records SET retry_at=NULL")
    await e.bot.service.process_due()
    assert record(e, e.u.alice) is None


@scenario
async def test_closed_dms_and_staff_cannot_release_higher_ranked(e):
    await setup(e)
    e.w.closed_dms.add(e.u.alice)
    reply = await jail(e, e.u.alice)
    assert "DMs are closed" in reply.text
    await jail(e, e.u.mod2, by=e.u.admin)
    reply = await e.bot.command(e.g, e.u.mod, "unjail", user=e.u.mod2)
    assert "administrator" in reply.text and record(e, e.u.mod2)
    assert "while you're jailed" not in reply.text
    reply = await e.bot.command(e.g, e.u.admin, "unjail", user=e.u.mod2)
    assert "Member released" in reply.text


@scenario
async def test_configuration(e):
    await setup(e)
    reply = await e.bot.command(e.g, e.u.admin, "jail config show")
    assert "1d" in reply.text and len(reply.components) == 3
    reply = await e.bot.click(e.g, e.u.admin, "config_duration")
    saved = await e.bot.submit_modal(e.g, e.u.admin, reply.modal, {"duration_value": "2d"})
    assert "2d" in saved.text
    await jail(e, e.u.carol, duration="")
    assert record(e, e.u.carol).expires_at - record(e, e.u.carol).started_at == 2 * 86400
    await e.bot.command(e.g, e.u.admin, "jail config duration", value="permanent")
    assert e.bot.service.db.get_config(e.g["id"]).default_duration == 0
    assert (await e.bot.command(e.g, e.u.admin, "jail config duration")).modal
    assert "Jail Room" in (await e.bot.command(e.g, e.u.admin, "jail config room")).text
    reply = await e.bot.command(e.g, e.u.admin, "jail config permissions")
    assert "Everything looks correct" in reply.text, reply.text

    # Change the staff role: access moves, neither role is edited.
    helpers = e.w.role(e.g, "Helpers", 15)
    e.bot.state.parse_guild_role_create({"guild_id": str(e.g["id"]), "role": e.g["roles"][helpers]})
    roles_before = {k: dict(v) for k, v in e.g["roles"].items()}
    reply = await e.bot.command(e.g, e.u.admin, "jail config staff-role")
    reply = await e.bot.select_role(e.g, e.u.admin, "jail_staff_role", helpers)
    assert "staff role is now" in reply.text, reply.text
    assert e.g["roles"] == roles_before
    assert not e.bot.can(e.g, e.u.mod, e.room)
    assert "Can't do that" in (await e.bot.command(e.g, e.u.mod, "jail list")).text
    await e.bot.command(e.g, e.u.admin, "jail config staff-role", role=e.r.mod)
    assert e.bot.can(e.g, e.u.mod, e.room)

    # Jail role changes are guarded.
    assert "Release all" in (await e.bot.command(e.g, e.u.admin, "jail config jail-role", role=helpers)).text
    await e.bot.command(e.g, e.u.mod, "unjail", user=e.u.carol)
    assert "nobody has" in (await e.bot.command(e.g, e.u.admin, "jail config jail-role", role=e.r.member)).text
    assert "staff role" in (await e.bot.command(e.g, e.u.admin, "jail config jail-role", role=e.r.mod)).text
    reply = await e.bot.command(e.g, e.u.admin, "jail config jail-role", role=helpers)
    assert "Jail role is now" in reply.text, reply.text
    await jail(e, e.u.carol)
    assert e.bot.roles(e.g, e.u.carol) == {helpers}


@scenario
async def test_context_menu_modal(e):
    await setup(e)
    reply = await e.bot.context_menu(e.g, e.u.mod, "Jail member", e.u.alice)
    done = await e.bot.submit_modal(e.g, e.u.mod, reply.modal,
                                    {"jail_duration": "30m", "jail_reason": "From the menu"})
    assert "From the menu" in done.text and record(e, e.u.alice)


@scenario
async def test_servers_are_independent(e):
    await setup(e)
    other = e.w.guild("Second server")
    staff = e.w.role(other, "Crew", 10)
    mod = e.w.member(other, roles=[staff])
    target = e.w.member(other)
    e.bot.state._add_guild_from_data(e.w.payload(other))
    await e.bot.command(other, other["owner"], "jail setup")
    await e.bot.select_role(other, other["owner"], "jail_setup_role", staff)
    await e.bot.command(other, mod, "jail member", user=target, reason="x")
    assert e.bot.service.db.active_record(other["id"], target)
    assert not e.bot.service.db.active_records(e.g["id"])
    assert e.bot.service.db.get_config(e.g["id"]).staff_role_id == e.r.mod
