# 🔒 Discord Jail System

A Discord bot that jails members: it saves their roles, confines them to one Jail Room,
and releases them automatically when the sentence ends. Python, discord.py 2.x, SQLite.
Works in many servers at once, each with its own settings.

## 1. Create the bot (once)

1. Open <https://discord.com/developers/applications> → **New Application**.
2. **Bot** tab → **Reset Token** and copy it. Keep it secret.
3. Same tab → turn on **Server Members Intent** (required).
4. Invite it with this link, replacing `YOUR_APPLICATION_ID` (from **General Information**):

   `https://discord.com/oauth2/authorize?client_id=YOUR_APPLICATION_ID&scope=bot+applications.commands&permissions=378242559056`

5. In **Server Settings → Roles**, drag the bot's role **above every role it should be able to remove**.

## 2. Run it

### On a bot host (bot-hosting and similar panels)

1. Upload the project files (or connect this GitHub repository).
2. Set the start / main file to `bot.py`. Python 3.11 or newer.
3. Dependencies come from `requirements.txt`.
4. Create a file named `.env` (copy `.env.example`) and set `DISCORD_TOKEN=...`.
5. Start the bot.

The database is the file `data/jail.db`. **Keep it when you update or redeploy**, it holds active
sentences and the roles to give back. On hosts that wipe files on each deploy (for example
Railway), attach a volume and set `DATABASE_PATH=/data/jail.db`.

### On your computer

```bash
python -m venv venv
venv\Scripts\activate          # Windows   (Linux/macOS: source venv/bin/activate)
pip install -r requirements.txt
copy .env.example .env         # Linux/macOS: cp .env.example .env
python bot.py
```

New slash commands can take a while to appear. Set `GUILD_ID` in `.env` to get them
instantly in one test server (they are then registered only there).

## 3. Set up your server

Run `/jail setup` as an administrator and pick your **existing** staff role. The bot creates
`🔒 Jailed`, the `🔒 JAIL SYSTEM` category and `🔐・jail-room`, or reuses them if present.
It never creates, renames or edits your staff role.

Then try `/jail member user:@someone duration:1m reason:test` with a test account.

## Commands

| Command | Who | What it does |
|---|---|---|
| `/jail setup` | Admin | Guided setup |
| `/jail member user reason [duration]` | Staff | Jail a member |
| Right-click member → Apps → **Jail member** | Staff | Same, with a form |
| `/unjail user` | Staff | Release early |
| `/jailtime [user]` | Staff (a jailed member can check their own) | Time remaining |
| `/jailinfo user` | Staff | Current sentence details |
| `/jail list` | Staff | Everyone jailed now |
| `/jail history [user]` | Staff | Past and current records |
| `/jail room` | Staff | Jail Room status |
| `/jail room-lock` / `room-unlock` | Staff | Mute / unmute the Jail Room |
| `/jail room-reset` | Admin | Repair or recreate role, room and permissions |
| `/jail config show` | Admin | Settings menu |
| `/jail config staff-role` | Admin | Change the staff role |
| `/jail config jail-role [role]` | Admin | View or change the jail role |
| `/jail config duration [value]` | Admin | Default duration (starts at 24h) |
| `/jail config room` | Admin | Manage the Jail Room |
| `/jail config log-channel [channel]` | Admin | Staff notifications channel |
| `/jail config permissions` | Admin | Check for permission problems |

Durations: `30m`, `24h`, `7d`, `1w2d` (1 minute to 365 days) or `permanent`.

Discord does not allow a command that has subcommands to be run by itself,
which is why the overview is `/jail config show` and not `/jail config`.

## How it behaves

- **Roles:** removable roles are saved, then removed. Roles the bot can't manage (Server Booster,
  bot integration roles) stay. Release restores the saved roles and keeps any added meanwhile.
- **Channels:** every other channel gets one "hide" entry for `🔒 Jailed`. If a kept role or a
  personal permission would still show a channel, the bot adds a temporary entry for that member
  and reverts it on release. New channels are hidden automatically.
- **Private channels:** the bot can only edit channels it can see. Setup lists any it couldn't;
  give the bot's role **View Channel** there and run `/jail setup` again.
- **Restarts and rejoins:** expired sentences are processed at startup, and leaving and
  rejoining does not end a sentence.
- **Safety:** nobody can jail themselves, the owner, bots, or anyone ranked equal or higher.
  Staff can't release someone who normally ranks above them.
- **Privacy:** jail notices, including the reason, are posted in the Jail Room, which every
  jailed member can read.

## Project layout

```
bot.py               entry point
jailbot/             self-contained discord.py extension
  service.py         jail, release, expiry, recovery
  resources.py       jail role, room and channel permissions
  permissions.py     who may do what
  db.py              SQLite storage
  cogs/              slash commands and event listeners
  views.py embeds.py menus, forms and messages
tests/               end-to-end tests against a simulated Discord
```

To add this to another discord.py bot later, copy `jailbot/`, set `bot.database_path`, enable the
members intent and call `await bot.load_extension("jailbot")`.

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

The tests run the real discord.py and SQLite against an in-memory imitation of Discord.
They do not connect to Discord, so also try the steps in section 3 on your own server.
