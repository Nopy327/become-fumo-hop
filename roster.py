"""Persistent community rules and roster; independent of hop subscriptions."""
import asyncio
import hashlib
import io
import json
import logging
import re
import time
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import tasks

LOG = logging.getLogger('fumo.roster')
CHANNEL_ID = 1574108071259668681
REGISTERED_ROLE = 1574109781982187550
REGIONS = {
    'Asia': 1578666223296708680,
    'Europe': 1578666222638333962,
    'Africa': 1578666224106344559,
    'North America': 1578666224769048786,
    'South America': 1578666225540669581,
    'Oceania': 1578666226560016454,
    'Antarctica': 1578666227486687322,
    'Moon': 1578666228195663932,
}
ABSENT = 'not in server'
GROUPS = (*REGIONS, 'Registered', ABSENT)
INITIAL_ABSENT = (
    'cirno960', 'rafbutt', 'goofman', 'TGU', 'pablo', 'reimuexterminating',
    'omar', 'mugetsubee', 'ori (leo nellie)', 'raven', 'saiul', 'BHYDSDX',
    'hajime', 'pixelpilot',
)
TITLE = 'Caution my Lovely Dumplings!'
IMAGE = Path(__file__).with_name('fumo_rules.webp')
COLOR = 0x9DCCFF
NO_MENTIONS = discord.AllowedMentions.none()


def clean_name(value):
    return ' '.join(str(value).split())[:100]


def key(value):
    return clean_name(value).casefold()


def aliases(name):
    # Recognize the original plain name and parenthesized aliases, only on unique matches.
    values = {key(name)}
    match = re.fullmatch(r'(.+?)\s*\(([^()]*)\)', name)
    if match:
        values.add(key(match[1]))
        values.update(key(part) for part in match[2].split('/'))
    return values - {''}


def member_names(member):
    return {key(value) for value in (member.name, member.display_name, getattr(member, 'global_name', None)) if value}


def role_ids(member):
    return {role.id for role in member.roles}


def region(member):
    ids = role_ids(member)
    found = [name for name, rid in REGIONS.items() if rid in ids]
    # Do not silently choose an arbitrary region if conflicting roles are assigned.
    return found[0] if len(found) == 1 else 'Registered'


class RosterStore:
    def __init__(self, db):
        self.db = db
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS community_roster (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                discord_id TEXT UNIQUE,
                name TEXT NOT NULL,
                category TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS community_roster_meta (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS community_roster_suppressed (
                discord_id TEXT PRIMARY KEY
            );
        ''')
        if self.meta('seeded') is None:
            with self.db:
                for name in INITIAL_ABSENT:
                    self.db.execute('INSERT INTO community_roster(discord_id,name,category) VALUES(NULL,?,?)', (name, ABSENT))
                self._meta('seeded', '1')

    def meta(self, name):
        row = self.db.execute('SELECT value FROM community_roster_meta WHERE key=?', (name,)).fetchone()
        return row[0] if row else None

    def _meta(self, name, value):
        self.db.execute('INSERT INTO community_roster_meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (name, str(value)))

    def set_meta(self, name, value):
        with self.db:
            self._meta(name, value)

    def entries(self):
        return list(self.db.execute('SELECT * FROM community_roster ORDER BY id'))

    def matches(self, name):
        target = key(name)
        return [r for r in self.entries() if key(r['name']) == target or r['discord_id'] == target]

    def add_plain(self, name):
        name = clean_name(name)
        if not name or self.matches(name):
            return False
        with self.db:
            self.db.execute('INSERT INTO community_roster(discord_id,name,category) VALUES(NULL,?,?)', (name, ABSENT))
        return True

    def delete(self, row, suppress=False):
        with self.db:
            if suppress and row['discord_id']:
                self.db.execute('INSERT OR IGNORE INTO community_roster_suppressed VALUES(?)', (row['discord_id'],))
            self.db.execute('DELETE FROM community_roster WHERE id=?', (row['id'],))

    def unsuppress(self, uid):
        with self.db:
            self.db.execute('DELETE FROM community_roster_suppressed WHERE discord_id=?', (str(uid),))

    def departure(self, member):
        uid = str(member.id)
        with self.db:
            row = self.db.execute('SELECT id FROM community_roster WHERE discord_id=?', (uid,)).fetchone()
            suppressed = self.db.execute('SELECT 1 FROM community_roster_suppressed WHERE discord_id=?', (uid,)).fetchone()
            if row:
                self.db.execute('UPDATE community_roster SET name=?,category=? WHERE id=?', (clean_name(member.display_name), ABSENT, row['id']))
            elif not suppressed and REGISTERED_ROLE in role_ids(member):
                self.db.execute('INSERT INTO community_roster(discord_id,name,category) VALUES(?,?,?)', (uid, clean_name(member.display_name), ABSENT))

    def reconcile(self, members):
        members = {str(m.id): m for m in members}
        known = {r['discord_id']: r for r in self.entries() if r['discord_id'] is not None}
        plain = [r for r in self.entries() if r['discord_id'] is None]
        suppressed = {r[0] for r in self.db.execute('SELECT discord_id FROM community_roster_suppressed')}
        # Index once, so matching does not repeatedly scan a large guild.
        name_index = {}
        for uid, member in members.items():
            if uid in suppressed:
                continue
            for name in member_names(member):
                name_index.setdefault(name, set()).add(uid)
        candidates = {}
        for row in plain:
            matches = set().union(*(name_index.get(name, set()) for name in aliases(row['name'])))
            if len(matches) == 1:
                uid = next(iter(matches))
                candidates.setdefault(uid, []).append(row)
        with self.db:
            for uid in suppressed:
                # Wait until role removal is actually visible in Discord's cache.
                if uid in members and REGISTERED_ROLE not in role_ids(members[uid]):
                    self.db.execute('DELETE FROM community_roster_suppressed WHERE discord_id=?', (uid,))
            for uid, row in known.items():
                m = members.get(uid)
                if m is None:
                    self.db.execute('UPDATE community_roster SET category=? WHERE id=? AND category<>?', (ABSENT, row['id'], ABSENT))
                else:
                    name, category = clean_name(m.display_name), region(m)
                    if (name, category) != (row['name'], row['category']):
                        self.db.execute('UPDATE community_roster SET name=?,category=? WHERE id=?', (name, category, row['id']))
            for uid, rows in candidates.items():
                if len(rows) != 1 or uid in suppressed:
                    continue
                row = rows[0]
                m = members[uid]
                if uid in known:
                    # A unique exact name/alias identifies the already-linked record.
                    self.db.execute('DELETE FROM community_roster WHERE id=?', (row['id'],))
                else:
                    self.db.execute('UPDATE community_roster SET discord_id=?,name=?,category=? WHERE id=?', (uid, clean_name(m.display_name), region(m), row['id']))
                    known[uid] = row
            for uid, m in members.items():
                if uid not in known and uid not in suppressed and REGISTERED_ROLE in role_ids(m):
                    self.db.execute('INSERT INTO community_roster(discord_id,name,category) VALUES(?,?,?)', (uid, clean_name(m.display_name), region(m)))

    def groups(self):
        groups = {name: [] for name in GROUPS}
        for row in self.entries():
            groups[row['category']].append(row['name'])
        # Preserve registration order for stability, and the original absent list order.
        return groups


# Display-only Unicode emoji removal. Static Unicode pictographic/emoji
# ranges avoid adding a runtime dependency or changing stored identities.
EMOJI_CHARS = re.compile(
    r'['
    r'\U000000a9\U000000ae\U0000203c\U00002049\U00002122\U00002139'
    r'\U00002194-\U00002199\U000021a9-\U000021aa\U0000231a-\U0000231b\U00002328'
    r'\U000023cf\U000023e9-\U000023f3\U000023f8-\U000023fa\U000024c2'
    r'\U000025aa-\U000025ab\U000025b6\U000025c0\U000025fb-\U000025fe'
    r'\U00002600-\U00002604\U0000260e\U00002611\U00002614-\U00002615\U00002618'
    r'\U0000261d\U00002620\U00002622-\U00002623\U00002626\U0000262a'
    r'\U0000262e-\U0000262f\U00002638-\U0000263a\U00002640\U00002642'
    r'\U00002648-\U00002653\U0000265f-\U00002660\U00002663\U00002665-\U00002666'
    r'\U00002668\U0000267b\U0000267e-\U0000267f\U00002692-\U00002697\U00002699'
    r'\U0000269b-\U0000269c\U000026a0-\U000026a1\U000026a7\U000026aa-\U000026ab'
    r'\U000026b0-\U000026b1\U000026bd-\U000026be\U000026c4-\U000026c5\U000026c8'
    r'\U000026ce-\U000026cf\U000026d1\U000026d3-\U000026d4\U000026e9-\U000026ea'
    r'\U000026f0-\U000026f5\U000026f7-\U000026fa\U000026fd\U00002702\U00002705'
    r'\U00002708-\U0000270d\U0000270f\U00002712\U00002714\U00002716\U0000271d'
    r'\U00002721\U00002728\U00002733-\U00002734\U00002744\U00002747\U0000274c'
    r'\U0000274e\U00002753-\U00002755\U00002757\U00002763-\U00002764'
    r'\U00002795-\U00002797\U000027a1\U000027b0\U000027bf\U00002934-\U00002935'
    r'\U00002b05-\U00002b07\U00002b1b-\U00002b1c\U00002b50\U00002b55\U00003030'
    r'\U0000303d\U00003297\U00003299\U0001f004\U0001f02c-\U0001f02f'
    r'\U0001f094-\U0001f09f\U0001f0af-\U0001f0b0\U0001f0c0\U0001f0cf-\U0001f0d0'
    r'\U0001f0f6-\U0001f0ff\U0001f170-\U0001f171\U0001f17e-\U0001f17f\U0001f18e'
    r'\U0001f191-\U0001f19a\U0001f1ae-\U0001f1ff\U0001f201-\U0001f20f\U0001f21a'
    r'\U0001f22f\U0001f232-\U0001f23a\U0001f23c-\U0001f23f\U0001f249-\U0001f25f'
    r'\U0001f266-\U0001f321\U0001f324-\U0001f393\U0001f396-\U0001f397'
    r'\U0001f399-\U0001f39b\U0001f39e-\U0001f3f0\U0001f3f3-\U0001f3f5'
    r'\U0001f3f7-\U0001f4fd\U0001f4ff-\U0001f53d\U0001f549-\U0001f54e'
    r'\U0001f550-\U0001f567\U0001f56f-\U0001f570\U0001f573-\U0001f57a\U0001f587'
    r'\U0001f58a-\U0001f58d\U0001f590\U0001f595-\U0001f596\U0001f5a4-\U0001f5a5'
    r'\U0001f5a8\U0001f5b1-\U0001f5b2\U0001f5bc\U0001f5c2-\U0001f5c4'
    r'\U0001f5d1-\U0001f5d3\U0001f5dc-\U0001f5de\U0001f5e1\U0001f5e3\U0001f5e8'
    r'\U0001f5ef\U0001f5f3\U0001f5fa-\U0001f64f\U0001f680-\U0001f6c5'
    r'\U0001f6cb-\U0001f6d2\U0001f6d5-\U0001f6e5\U0001f6e9\U0001f6eb-\U0001f6f0'
    r'\U0001f6f3-\U0001f6ff\U0001f7da-\U0001f7ff\U0001f80c-\U0001f80f'
    r'\U0001f848-\U0001f84f\U0001f85a-\U0001f85f\U0001f888-\U0001f88f'
    r'\U0001f8ae-\U0001f8af\U0001f8bc-\U0001f8bf\U0001f8c2-\U0001f8cf'
    r'\U0001f8d9-\U0001f8ff\U0001f90c-\U0001f93a\U0001f93c-\U0001f945'
    r'\U0001f947-\U0001f9ff\U0001fa58-\U0001fa5f\U0001fa6e-\U0001faff'
    r'\U0001fc00-\U0001fffd'
    r']'
)
EMOJI_MARKUP = re.compile(r'<a?:[A-Za-z0-9_]+:\d+>')
KEYCAP = re.compile(r'[0-9#*]\ufe0f?\u20e3')
EMOJI_FORMAT = re.compile(r'[\ufe0e\ufe0f\u20e3\U000e0020-\U000e007f]')
ROSTER_LAYOUT_VERSION = 'aligned-v2'


def display_name(name):
    name = EMOJI_MARKUP.sub('', name)
    name = KEYCAP.sub('', name)
    # Remove ZWJ when part of an emoji sequence, not in ordinary scripts.
    name = re.sub(EMOJI_CHARS.pattern + r'(?:[\ufe0e\ufe0f]|\u200d)*', '', name)
    name = EMOJI_FORMAT.sub('', name)
    return ' '.join(name.split()) or '(unnamed)'


def safe_name(name):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(display_name(name)))


def rules_view():
    view = discord.ui.LayoutView(timeout=None)
    card = discord.ui.Container(accent_color=COLOR)
    card.add_item(discord.ui.TextDisplay(
        f'# {TITLE}\n'
        'This server is meant for people who play Become Fumo occasionally or regularly.\n\n'
        'Please also subscribe to the bot with `/subscribe`.\n\n'
        'Use `/hop` in general to invite everyone to play Befumo.'))
    card.add_item(discord.ui.Separator())
    card.add_item(discord.ui.TextDisplay(
        '# Rules:\n'
        '• @everyone only for Become Fumo and reasonable purposes.\n\n'
        '• No brainrot or braintalk allowed.\n\n'
        '• Stay family-friendly.\n\n'
        '• Keep Befumo chat for Befumo-related discussions, screenshots and content.'))
    card.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem('attachment://fumo_rules.webp')))
    view.add_item(card)
    return view


def aligned_row(category, names):
    # Fixed-width region column; continuation lines align with the names.
    width = max(map(len, GROUPS)) + 2
    prefix = category.ljust(width)
    indent = ' ' * width
    lines = []
    line = prefix
    for i, name in enumerate(names):
        # A username must never close the surrounding Markdown code block.
        name = display_name(name).replace('`', 'ˋ')
        token = name + (',' if i < len(names) - 1 else '')
        space = '' if line == prefix or line == indent else ' '
        if line != prefix and len(line) + len(space) + len(token) > 76:
            lines.append(line)
            line = indent + token
        else:
            line += space + token
    lines.append(line)
    return '\n'.join(lines)


def roster_view(groups):
    total = sum(len(names) for names in groups.values())
    present = total - len(groups[ABSENT])
    footer = f'{total} users — {present} users in server\nCurrent list'
    sections = [aligned_row(category, names)
                for category, names in groups.items() if names and category != ABSENT]
    absent = aligned_row(ABSENT, groups[ABSENT]) if groups[ABSENT] else ''
    present_text = '```\n' + '\n'.join(sections) + '\n```' if sections else ''
    absent_text = '```\n' + absent + '\n```' if absent else ''
    view = discord.ui.LayoutView(timeout=None)
    card = discord.ui.Container(accent_color=COLOR)
    files = []
    # Discord's Components V2 text budget is 4000 characters per message.
    if len(present_text) + len(absent_text) + len(footer) + 10 > 3900:
        full = '\n'.join(sections + ([absent] if absent else [])) + '\n\n' + footer
        files.append(discord.File(io.BytesIO(full.encode('utf-8')), filename='registered-fumos.txt'))
        card.add_item(discord.ui.TextDisplay('The full list exceeds Discord’s message limit. See the attached current list.'))
        card.add_item(discord.ui.File('attachment://registered-fumos.txt'))
    else:
        if sections:
            card.add_item(discord.ui.TextDisplay(present_text))
        if absent:
            if sections:
                card.add_item(discord.ui.Separator())
            card.add_item(discord.ui.TextDisplay(absent_text))
    if sections or absent:
        card.add_item(discord.ui.Separator())
    card.add_item(discord.ui.TextDisplay(f'-# {footer.splitlines()[0]}\n-# Current list'))
    view.add_item(card)
    return view, files


class CommunityRoster:
    def __init__(self, bot):
        self.bot = bot
        self.store = RosterStore(bot.store.db)
        self.lock = asyncio.Lock()
        self.dirty = True
        self.last_sync = 0.0
        self.last_error = 0.0
        self.retry_after = 0.0
        self.startup_cleanup_done = False

    def request_sync(self):
        self.dirty = True

    def start(self):
        if not self.maintenance.is_running():
            self.maintenance.start()

    async def close(self):
        task = self.maintenance.get_task()
        self.maintenance.cancel()
        if task:
            await asyncio.gather(task, return_exceptions=True)

    def register_commands(self, tree, guild):
        @tree.command(name='register', description='Add a registered Fumo by name.', guild=guild)
        @app_commands.default_permissions(administrator=True)
        async def register(interaction: discord.Interaction, name: str):
            if not self.authorized(interaction):
                await interaction.response.send_message('Administrator permission required.', ephemeral=True)
                return
            if not clean_name(name) or len(name) > 100:
                await interaction.response.send_message('Enter a name of 1–100 characters.', ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True)
            async with self.lock:
                added = self.store.add_plain(name)
                self.request_sync()
            await interaction.followup.send('Registered. The list will update automatically.' if added else 'That name is already registered.', ephemeral=True, allowed_mentions=NO_MENTIONS)

        @tree.command(name='unregister', description='Permanently remove a registered Fumo by name or Discord ID.', guild=guild)
        @app_commands.default_permissions(administrator=True)
        async def unregister(interaction: discord.Interaction, name: str):
            if not self.authorized(interaction):
                await interaction.response.send_message('Administrator permission required.', ephemeral=True)
                return
            await interaction.response.defer(ephemeral=True)
            async with self.lock:
                rows = self.store.matches(name)
                if len(rows) != 1:
                    text = 'No matching registration.' if not rows else 'Multiple matching names. Use the Discord user ID instead.'
                else:
                    row = rows[0]
                    guild_obj = interaction.guild
                    member = None
                    if row['discord_id']:
                        uid = int(row['discord_id'])
                        member = guild_obj.get_member(uid)
                        if member is None:
                            try:
                                member = await guild_obj.fetch_member(uid)
                            except discord.NotFound:
                                pass
                            except discord.HTTPException:
                                await interaction.followup.send('Could not verify membership. Nothing was removed.', ephemeral=True)
                                return
                    role = guild_obj.get_role(REGISTERED_ROLE)
                    if member is not None and role is not None and role in member.roles:
                        try:
                            await member.remove_roles(role, reason='Community roster /unregister')
                        except discord.HTTPException:
                            await interaction.followup.send('Cannot remove the Registered role. Check Manage Roles and role hierarchy. Nothing was removed.', ephemeral=True)
                            return
                    self.store.delete(row, suppress=member is not None and role is not None and role in member.roles)
                    self.request_sync()
                    text = 'Registration permanently removed.'
            await interaction.followup.send(text, ephemeral=True, allowed_mentions=NO_MENTIONS)

    def authorized(self, interaction):
        return interaction.guild_id == self.bot.guild_id and interaction.permissions.administrator

    def member_updated(self, before, after):
        if before.guild.id != self.bot.guild_id:
            return
        before_roles, after_roles = role_ids(before), role_ids(after)
        if REGISTERED_ROLE not in before_roles and REGISTERED_ROLE in after_roles:
            self.store.unsuppress(after.id)
        if (before_roles != after_roles or before.display_name != after.display_name
                or before.name != after.name):
            self.request_sync()

    def member_left(self, member):
        if member.guild.id == self.bot.guild_id:
            self.store.departure(member)
            self.request_sync()

    async def find_message(self, channel, kind):
        saved = self.store.meta(kind + '_message')
        if saved:
            try:
                message = await channel.fetch_message(int(saved))
                if message.author.id == self.bot.user.id:
                    return message
            except discord.NotFound:
                pass
        # Recover existing cards if their saved IDs are missing (e.g. database reset).
        async for message in channel.history(limit=100):
            if message.author.id != self.bot.user.id:
                continue
            raw = repr([c.to_dict() for c in message.components])
            marker = TITLE if kind == 'rules' else 'Current list'
            if marker in raw:
                self.store.set_meta(kind + '_message', message.id)
                return message
        return None

    async def remove_previous_cards(self, channel):
        # Only once per process startup, not on gateway reconnects or live updates.
        if self.startup_cleanup_done:
            return
        if not IMAGE.is_file():
            raise RuntimeError('Rules image is missing; existing cards left unchanged.')
        rules = await self.find_message(channel, 'rules')
        roster = await self.find_message(channel, 'roster')
        seen = set()
        for message in (rules, roster):
            if message is None or message.id in seen:
                continue
            seen.add(message.id)
            try:
                await message.delete()
            except discord.NotFound:
                pass
        # Mark cleanup complete before sending, so a failed second send can retry
        # without deleting the newly created rules card.
        self.startup_cleanup_done = True

    async def sync_messages(self, channel):
        rules = await self.find_message(channel, 'rules')
        if rules is None:
            image = discord.File(IMAGE, filename='fumo_rules.webp')
            try:
                rules = await channel.send(view=rules_view(), file=image, allowed_mentions=NO_MENTIONS)
            finally:
                image.close()
            self.store.set_meta('rules_message', rules.id)
        groups = self.store.groups()
        digest = hashlib.sha256(json.dumps([ROSTER_LAYOUT_VERSION, groups], ensure_ascii=False).encode()).hexdigest()
        message = await self.find_message(channel, 'roster')
        if message is not None and self.store.meta('roster_digest') == digest and self.store.meta('roster_digest_message') == str(message.id):
            return
        view, files = roster_view(groups)
        try:
            if message is None:
                message = await channel.send(view=view, files=files, allowed_mentions=NO_MENTIONS)
            else:
                await message.edit(view=view, attachments=files, allowed_mentions=NO_MENTIONS)
        finally:
            for file in files:
                file.close()
        with self.store.db:
            self.store._meta('roster_message', message.id)
            self.store._meta('roster_digest', digest)
            self.store._meta('roster_digest_message', message.id)

    @tasks.loop(seconds=10)
    async def maintenance(self):
        if (not self.bot.is_ready() or time.monotonic() < self.retry_after
                or (not self.dirty and time.monotonic() - self.last_sync < 300)):
            return
        try:
            async with self.lock:
                self.dirty = False
                guild = self.bot.get_guild(self.bot.guild_id)
                if guild is None or guild.unavailable:
                    raise RuntimeError('Guild is unavailable.')
                if not guild.chunked:
                    await guild.chunk(cache=True)
                if not guild.chunked:
                    raise RuntimeError('Member cache is incomplete; roster unchanged.')
                missing = [rid for rid in (REGISTERED_ROLE, *REGIONS.values()) if guild.get_role(rid) is None]
                if missing:
                    raise RuntimeError(f'Configured roster roles missing: {missing}')
                channel = self.bot.get_channel(CHANNEL_ID) or await self.bot.fetch_channel(CHANNEL_ID)
                if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id:
                    raise RuntimeError('Roster channel is not a text channel in the configured guild.')
                self.store.reconcile(guild.members)
                await self.remove_previous_cards(channel)
                await self.sync_messages(channel)
                self.last_sync = time.monotonic()
        except Exception:
            self.dirty = True
            self.retry_after = time.monotonic() + 60
            if not self.last_error or time.monotonic() - self.last_error >= 60:
                self.last_error = time.monotonic()
                LOG.exception('Community roster update deferred; hop features continue independently.')

    @maintenance.before_loop
    async def before_maintenance(self):
        await self.bot.wait_until_ready()
