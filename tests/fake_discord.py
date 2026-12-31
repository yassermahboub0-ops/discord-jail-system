"""An in-memory Discord that the real discord.py library runs against.

Gateway events and interactions are fed through discord.py's own parsers, and
REST calls are answered here while enforcing Discord's role-hierarchy and
permission rules. Nothing touches the network.
"""

from __future__ import annotations

import asyncio
import itertools
from datetime import datetime, timezone

import discord
from discord.webhook.async_ import async_context

from bot import JailBot

NOW = lambda: datetime.now(timezone.utc).isoformat()
P = discord.Permissions


def perms(**kwargs) -> str:
    return str(P(**kwargs).value)


class Resp:
    def __init__(self, status):
        self.status = status
        self.reason = "fake"


def forbidden(msg="Missing Permissions"):
    return discord.Forbidden(Resp(403), {"code": 50013, "message": msg})


def not_found(msg="Unknown"):
    return discord.NotFound(Resp(404), {"code": 10000, "message": msg})


class World:
    """Server-side truth for one or more guilds. Survives bot restarts."""

    def __init__(self):
        self._ids = itertools.count(1000)
        self.guilds: dict[int, dict] = {}
        self.users: dict[int, dict] = {}
        self.messages: list[dict] = []   # channel messages and DMs
        self.dm_channels: dict[int, int] = {}
        self.closed_dms: set[int] = set()
        self.bot_user = self.user("JailBot", bot=True)

    def nid(self) -> int:
        return next(self._ids) << 22

    def user(self, name, bot=False) -> dict:
        uid = self.nid()
        self.users[uid] = {"id": str(uid), "username": name, "discriminator": "0",
                           "avatar": None, "bot": bot, "global_name": name}
        return self.users[uid]

    # -- building ----------------------------------------------------------
    def guild(self, name="Test Server", bot_permissions: P | None = None):
        gid = self.nid()
        owner = self.user("owner")
        g = {"id": gid, "name": name, "owner_id": int(owner["id"]),
             "roles": {}, "channels": {}, "members": {}}
        self.guilds[gid] = g
        self.role(g, "@everyone", 0, rid=gid,
                  view_channel=True, send_messages=True, read_message_history=True)
        self.member(g, int(owner["id"]))
        g["owner"] = int(owner["id"])
        if bot_permissions is None:
            from jailbot.permissions import REQUIRED_BOT_PERMISSIONS
            bot_permissions = P(**{p: True for p in REQUIRED_BOT_PERMISSIONS})
        managed = self.role(g, "JailBot", 50, managed=True)
        g["roles"][managed]["permissions"] = str(bot_permissions.value)
        g["bot_role"] = managed
        self.member(g, int(self.bot_user["id"]), [managed])
        return g

    def role(self, g, name, position, *, rid=None, managed=False, **permissions) -> int:
        rid = rid or self.nid()
        g["roles"][rid] = {"id": str(rid), "name": name, "position": position, "color": 0,
                           "hoist": False, "managed": managed, "mentionable": False,
                           "permissions": perms(**permissions), "flags": 0}
        return rid

    def member(self, g, uid=None, roles=(), name="user") -> int:
        uid = uid or int(self.user(name)["id"])
        g["members"][uid] = {"user": self.users[uid], "roles": [str(r) for r in roles],
                             "joined_at": NOW(), "deaf": False, "mute": False, "flags": 0}
        return uid

    def channel(self, g, name, kind=0, parent=None, overwrites=()) -> int:
        cid = self.nid()
        g["channels"][cid] = {"id": str(cid), "guild_id": str(g["id"]), "type": kind, "name": name,
                              "position": len(g["channels"]), "parent_id": str(parent) if parent else None,
                              "permission_overwrites": [dict(o) for o in overwrites], "nsfw": False,
                              "bitrate": 64000, "user_limit": 0}
        return cid

    @staticmethod
    def overwrite(target, kind=0, allow=None, deny=None):
        return {"id": str(target), "type": kind, "allow": perms(**(allow or {})),
                "deny": perms(**(deny or {}))}

    def payload(self, g) -> dict:
        return {"id": str(g["id"]), "name": g["name"], "owner_id": str(g["owner_id"]),
                "roles": list(g["roles"].values()), "channels": list(g["channels"].values()),
                "members": list(g["members"].values()), "member_count": len(g["members"]),
                "emojis": [], "stickers": [], "features": [], "threads": [], "voice_states": []}


class FakeHTTP:
    def __init__(self, client: "Client"):
        self.c = client
        self.w = client.world

    # -- helpers --------------------------------------------------------------
    def _guild(self, gid):
        return self.w.guilds[int(gid)]

    def _find_channel(self, cid):
        for g in self.w.guilds.values():
            if int(cid) in g["channels"]:
                return g, g["channels"][int(cid)]
        raise not_found("Unknown Channel")

    def _me(self, g):
        return self.c.bot.get_guild(g["id"]).me

    def _top(self, g):
        me = g["members"][int(self.w.bot_user["id"])]
        return max([0] + [g["roles"][int(r)]["position"] for r in me["roles"] if int(r) in g["roles"]])

    def _need(self, g, name):
        if not getattr(self._me(g).guild_permissions, name):
            raise forbidden(f"Missing {name}")

    def _check_role_change(self, g, rid):
        role = g["roles"].get(int(rid))
        if role is None:
            raise not_found("Unknown Role")
        if role["managed"] or role["position"] >= self._top(g):
            raise forbidden(f"Role {role['name']} is not assignable")

    def _check_overwrites(self, g, cid, entries, old):
        """A bot needs Manage Roles, access to the channel, and may only change bits it has."""
        self._need(g, "manage_roles")
        if cid is not None:
            channel = self.c.bot.get_guild(g["id"]).get_channel(cid)
            if channel is not None and not channel.permissions_for(self._me(g)).view_channel:
                raise forbidden("Missing Access")
        have = self._me(g).guild_permissions.value
        before = {int(o["id"]): (int(o["allow"]), int(o["deny"])) for o in old}
        for o in entries:
            allow, deny = before.get(int(o["id"]), (0, 0))
            changed = (int(o["allow"]) ^ allow) | (int(o["deny"]) ^ deny)
            if changed & ~have:
                raise forbidden(f"Overwrite uses permissions the bot lacks: {P(changed & ~have)!r}")

    def emit_channel(self, ch, event="update"):
        getattr(self.c.state, f"parse_channel_{event}")(dict(ch))

    def emit_member(self, g, uid):
        self.c.state.parse_guild_member_update({**g["members"][uid], "guild_id": str(g["id"])})

    # -- roles ------------------------------------------------------------------
    async def create_role(self, guild_id, *, reason=None, **fields):
        g = self._guild(guild_id)
        self._need(g, "manage_roles")
        rid = self.w.role(g, fields.get("name", "new role"), 1)
        g["roles"][rid]["permissions"] = str(fields.get("permissions", "0"))
        self.c.state.parse_guild_role_create({"guild_id": str(g["id"]), "role": dict(g["roles"][rid])})
        return dict(g["roles"][rid])

    async def edit_role(self, guild_id, role_id, *, reason=None, **fields):
        g = self._guild(guild_id)
        self._need(g, "manage_roles")
        self._check_role_change(g, role_id)
        g["roles"][int(role_id)].update({k: str(v) if k == "permissions" else v for k, v in fields.items()})
        data = dict(g["roles"][int(role_id)])
        self.c.state.parse_guild_role_update({"guild_id": str(g["id"]), "role": data})
        return data

    async def add_role(self, guild_id, user_id, role_id, *, reason=None):
        g = self._guild(guild_id)
        self._need(g, "manage_roles")
        self._check_role_change(g, role_id)
        roles = g["members"][int(user_id)]["roles"]
        if str(role_id) not in roles:
            roles.append(str(role_id))
        self.emit_member(g, int(user_id))

    async def edit_member(self, guild_id, user_id, *, reason=None, **fields):
        g = self._guild(guild_id)
        member = g["members"].get(int(user_id))
        if member is None:
            raise not_found("Unknown Member")
        if "roles" in fields:
            self._need(g, "manage_roles")
            new = {str(r) for r in fields["roles"]}
            for rid in new.symmetric_difference(member["roles"]):
                self._check_role_change(g, rid)
            member["roles"] = sorted(new)
        if "channel_id" in fields:
            self._need(g, "move_members")
        self.emit_member(g, int(user_id))
        return dict(member)

    async def get_member(self, guild_id, member_id):
        g = self._guild(guild_id)
        if int(member_id) not in g["members"]:
            raise not_found("Unknown Member")
        return dict(g["members"][int(member_id)])

    # -- channels ------------------------------------------------------------------
    async def create_channel(self, guild_id, channel_type, *, reason=None, **options):
        g = self._guild(guild_id)
        self._need(g, "manage_channels")
        overwrites = [dict(o, id=str(o["id"])) for o in options.get("permission_overwrites", [])]
        if overwrites:
            self._check_overwrites(g, None, overwrites, [])
        cid = self.w.channel(g, options["name"], int(channel_type), options.get("parent_id"), overwrites)
        self.emit_channel(g["channels"][cid], "create")
        return dict(g["channels"][cid])

    async def edit_channel(self, channel_id, *, reason=None, **options):
        g, ch = self._find_channel(channel_id)
        self._need(g, "manage_channels")
        if "permission_overwrites" in options:
            new = [dict(o, id=str(o["id"])) for o in options["permission_overwrites"]]
            self._check_overwrites(g, int(channel_id), new, ch["permission_overwrites"])
            ch["permission_overwrites"] = new
        if "parent_id" in options:
            ch["parent_id"] = str(options["parent_id"])
        self.emit_channel(ch)
        return dict(ch)

    async def edit_channel_permissions(self, channel_id, target, allow, deny, type, *, reason=None):
        g, ch = self._find_channel(channel_id)
        entry = {"id": str(target), "type": int(type), "allow": str(allow), "deny": str(deny)}
        old = [o for o in ch["permission_overwrites"] if o["id"] == str(target)]
        self._check_overwrites(g, int(channel_id), [entry], old)
        ch["permission_overwrites"] = [o for o in ch["permission_overwrites"]
                                       if o["id"] != str(target)] + [entry]
        self.emit_channel(ch)

    async def delete_channel_permissions(self, channel_id, target, *, reason=None):
        g, ch = self._find_channel(channel_id)
        self._need(g, "manage_roles")
        ch["permission_overwrites"] = [o for o in ch["permission_overwrites"] if o["id"] != str(target)]
        self.emit_channel(ch)

    # -- messages ----------------------------------------------------------------------
    async def start_private_message(self, user_id):
        cid = self.w.dm_channels.setdefault(int(user_id), self.w.nid())
        return {"id": str(cid), "type": 1, "recipients": [self.w.users[int(user_id)]]}

    async def send_message(self, channel_id, *, params):
        dm_user = next((u for u, c in self.w.dm_channels.items() if c == int(channel_id)), None)
        if dm_user in self.w.closed_dms:
            raise forbidden("Cannot send messages to this user")
        if dm_user is None:
            g, _ = self._find_channel(channel_id)
            channel = self.c.bot.get_guild(g["id"]).get_channel(int(channel_id))
            if not channel.permissions_for(self._me(g)).send_messages:
                raise forbidden("Missing Access")
        payload = params.payload
        self.w.messages.append({"channel": int(channel_id), "dm_user": dm_user, **payload})
        return {"id": str(self.w.nid()), "channel_id": str(channel_id), "type": 0,
                "content": payload.get("content") or "", "author": self.w.bot_user,
                "attachments": [], "embeds": payload.get("embeds", []), "mentions": [],
                "mention_roles": [], "mention_everyone": False, "pinned": False, "tts": False,
                "timestamp": NOW(), "edited_timestamp": None}


class Adapter:
    """Receives interaction responses and follow-ups."""

    def __init__(self):
        self.replies: list[dict] = []

    async def create_interaction_response(self, interaction_id, token, *, session, params,
                                          proxy=None, proxy_auth=None):
        payload = params.payload
        kind = payload["type"]
        data = payload.get("data") or {}
        if kind == 9:
            self.replies.append({"token": token, "modal": data})
        elif kind != 5:  # 5 = "thinking…", the real reply arrives as a follow-up
            self.replies.append({"token": token, "type": kind, **data})
        return {"interaction": {"id": str(interaction_id), "type": 2}}

    async def execute_webhook(self, webhook_id, token, *, session, payload=None, **kwargs):
        self.replies.append({"token": token, **payload})
        return {"id": "1", "channel_id": "1", "type": 0, "content": "", "author": {
            "id": "1", "username": "b", "discriminator": "0", "avatar": None}, "attachments": [],
            "embeds": payload.get("embeds", []), "mentions": [], "mention_roles": [],
            "mention_everyone": False, "pinned": False, "tts": False, "timestamp": NOW(),
            "edited_timestamp": None}


class Reply:
    def __init__(self, raw: dict):
        self.raw = raw
        self.modal = raw.get("modal")
        self.embeds = raw.get("embeds") or []
        parts = []
        for e in self.embeds:
            parts += [e.get("title", ""), e.get("description", "")]
            parts += [f"{f['name']}: {f['value']}" for f in e.get("fields", [])]
        self.text = "\n".join(parts)
        self.ephemeral = bool(raw.get("flags", 0) & 64)
        self.components = [c for row in raw.get("components", []) for c in row.get("components", [])]


class Client:
    """One running bot process connected to a World."""

    def __init__(self, world: World, db_path: str):
        self.world = world
        self.db_path = db_path
        self.tokens = itertools.count(1)

    async def start(self):
        self.adapter = Adapter()
        async_context.set(self.adapter)
        self.bot = JailBot(self.db_path)
        self.bot.loop = asyncio.get_running_loop()
        self.state = self.bot._connection
        self.http = FakeHTTP(self)
        for name in dir(FakeHTTP):
            if not name.startswith("_") and not name.startswith("emit"):
                setattr(self.bot.http, name, getattr(self.http, name))
        self.state.user = discord.ClientUser(state=self.state, data=self.world.bot_user)
        self.state.application_id = int(self.world.bot_user["id"])
        self.bot._ready = asyncio.Event()
        for g in self.world.guilds.values():
            self.state._add_guild_from_data(self.world.payload(g))
        await self.bot.load_extension("jailbot")
        self.errors = []

        async def on_error(event, *args, **kwargs):
            import traceback
            self.errors.append(f"{event}: {traceback.format_exc()}")

        self.bot.on_error = on_error
        self.service = self.bot.jail_service
        return self

    async def ready(self):
        self.bot._ready.set()
        self.bot.dispatch("ready")
        await self.settle()

    async def stop(self):
        await self.settle()
        for name in list(self.bot.extensions):
            await self.bot.unload_extension(name)
        self.service.db.close()

    async def settle(self):
        """Let listeners and interaction handlers finish."""
        current = asyncio.current_task()
        for _ in range(200):
            await asyncio.sleep(0)
            busy = [t for t in asyncio.all_tasks()
                    if t is not current and not t.done() and self._is_handler(t)]
            if not busy:
                return
            await asyncio.wait(busy, timeout=0.2)
        raise AssertionError(f"handlers never finished: {busy}")

    @staticmethod
    def _is_handler(task) -> bool:
        """Listeners, commands and component callbacks - not timers or background loops."""
        name = task.get_name()
        if "timeout" in name:
            return False
        if name.startswith(("discord.py:", "discord-ui", "CommandTree")):
            return True
        return "recover_all" in repr(task.get_coro())

    # -- driving interactions ---------------------------------------------------------
    def _base(self, g, uid, kind, data):
        guild = self.bot.get_guild(g["id"])
        channel = next((c for c in g["channels"].values() if c["type"] == 0), None)
        token = f"t{next(self.tokens)}"
        member = dict(g["members"][uid])
        member["permissions"] = str(guild.get_member(uid).guild_permissions.value)
        payload = {"id": str(self.world.nid()), "application_id": self.world.bot_user["id"],
                   "type": kind, "token": token, "version": 1, "guild_id": str(g["id"]),
                   "member": member, "data": data, "locale": "en-US", "guild_locale": "en-US",
                   "app_permissions": "0", "entitlements": [], "authorizing_integration_owners": {},
                   "context": 0, "attachment_size_limit": 1,
                   "channel_id": channel["id"] if channel else "1",
                   "channel": channel or {"id": "1", "type": 0, "name": "x", "position": 0}}
        return token, payload

    async def _deliver(self, token, payload) -> list[Reply]:
        start = len(self.adapter.replies)
        self.state.parse_interaction_create(payload)
        await self.settle()
        return [Reply(r) for r in self.adapter.replies[start:] if r["token"] == token]

    async def command(self, g, uid, path: str, **options) -> Reply:
        """command(g, uid, 'jail member', user=123, reason='x')"""
        names = path.split()
        resolved = {"users": {}, "members": {}, "roles": {}, "channels": {}}
        opts = []
        for key, value in options.items():
            if key in ("user",):
                opts.append({"name": key, "type": 6, "value": str(value)})
                resolved["users"][str(value)] = self.world.users[value]
                if value in g["members"]:
                    m = dict(g["members"][value])
                    m.pop("user")
                    m["permissions"] = "0"
                    resolved["members"][str(value)] = m
            elif key == "role" and value is not None:
                opts.append({"name": key, "type": 8, "value": str(value)})
                resolved["roles"][str(value)] = g["roles"][value]
            elif key == "channel":
                opts.append({"name": key, "type": 7, "value": str(value)})
                resolved["channels"][str(value)] = {**g["channels"][value], "permissions": "0"}
            else:
                opts.append({"name": key, "type": 3, "value": value})
        for name in reversed(names[1:]):
            leaf = name == names[-1]
            opts = [{"name": name, "type": 1 if leaf else 2, "options": opts}]
        data = {"id": "1", "name": names[0], "type": 1, "options": opts, "resolved": resolved}
        token, payload = self._base(g, uid, 2, data)
        replies = await self._deliver(token, payload)
        assert replies, f"/{path} got no reply. Errors: {self.errors}"
        return replies[-1]

    async def context_menu(self, g, uid, name, target) -> Reply:
        m = dict(g["members"][target])
        m.pop("user")
        m["permissions"] = "0"
        data = {"id": "1", "name": name, "type": 2, "target_id": str(target),
                "resolved": {"users": {str(target): self.world.users[target]}, "members": {str(target): m}}}
        return (await self._deliver(*self._base(g, uid, 2, data)))[-1]

    async def select_role(self, g, uid, custom_id, role) -> Reply:
        data = {"custom_id": custom_id, "component_type": 6, "values": [str(role)],
                "resolved": {"roles": {str(role): g["roles"][role]}}}
        return await self._component(g, uid, data)

    async def click(self, g, uid, custom_id) -> Reply:
        return await self._component(g, uid, {"custom_id": custom_id, "component_type": 2})

    async def _component(self, g, uid, data) -> Reply:
        token, payload = self._base(g, uid, 3, data)
        payload["message"] = {"id": "0", "channel_id": payload["channel_id"], "type": 0, "content": "",
                              "author": self.world.bot_user, "attachments": [], "embeds": [],
                              "mentions": [], "mention_roles": [], "mention_everyone": False,
                              "pinned": False, "tts": False, "timestamp": NOW(),
                              "edited_timestamp": None, "flags": 64}
        replies = await self._deliver(token, payload)
        assert replies, f"{data['custom_id']} got no reply. Errors: {self.errors}"
        return replies[-1]

    async def submit_modal(self, g, uid, modal: dict, values: dict) -> Reply:
        rows = [{"type": 1, "components": [{"type": 4, "custom_id": k, "value": v}]}
                for k, v in values.items()]
        data = {"custom_id": modal["custom_id"], "components": rows}
        replies = await self._deliver(*self._base(g, uid, 5, data))
        assert replies, f"modal got no reply. Errors: {self.errors}"
        return replies[-1]

    # -- things other people do on the server -----------------------------------------
    async def create_channel(self, g, name, **kwargs):
        cid = self.world.channel(g, name, **kwargs)
        self.http.emit_channel(g["channels"][cid], "create")
        await self.settle()
        return cid

    async def give_role(self, g, uid, role):
        g["members"][uid]["roles"].append(str(role))
        self.http.emit_member(g, uid)
        await self.settle()

    async def take_role(self, g, uid, role):
        g["members"][uid]["roles"].remove(str(role))
        self.http.emit_member(g, uid)
        await self.settle()

    async def leave(self, g, uid):
        member = g["members"].pop(uid)
        self.state.parse_guild_member_remove({"guild_id": str(g["id"]), "user": member["user"]})
        await self.settle()

    async def join(self, g, uid):
        self.world.member(g, uid)
        self.state.parse_guild_member_add({**g["members"][uid], "guild_id": str(g["id"])})
        await self.settle()

    def delete_channel(self, g, cid):
        self.state.parse_channel_delete(g["channels"].pop(cid))

    def delete_role(self, g, rid):
        del g["roles"][rid]
        for m in g["members"].values():
            m["roles"] = [r for r in m["roles"] if r != str(rid)]
        self.state.parse_guild_role_delete({"guild_id": str(g["id"]), "role_id": str(rid)})

    # -- assertions helpers --------------------------------------------------------------
    def guild(self, g) -> discord.Guild:
        return self.bot.get_guild(g["id"])

    def roles(self, g, uid) -> set[int]:
        return {int(r) for r in g["members"][uid]["roles"]}

    def can(self, g, uid, cid, perm="view_channel") -> bool:
        guild = self.guild(g)
        return getattr(guild.get_channel(cid).permissions_for(guild.get_member(uid)), perm)
