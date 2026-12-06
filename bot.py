import argparse
import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

from recipients import resolve_recipients
from roblox import PublicServerTracker, ServerUnavailable, resolve_server
from fumocam_tracker import FumocamTracker
from settings import ROOT, credentials, load_config
from store import SessionError, Store
from hop_alerts import HopAlerts, milestone_message
from ui import SessionView
from roster import CommunityRoster

LOG = logging.getLogger('fumo')
NO_MENTIONS = discord.AllowedMentions.none()
GENERAL_CHANNEL_ID = 1574464769610752165
ANNOUNCEMENT_CHANNEL_ID = 1574107406676267100


class HopBot(discord.Client):
    def __init__(self, config, guild_id, channel_id, store):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.members = True
        super().__init__(intents=intents, allowed_mentions=NO_MENTIONS)
        self.config = config
        self.guild_id = guild_id
        self.channel_id = GENERAL_CHANNEL_ID
        self.store = store
        self.alerts = HopAlerts(store.db)
        self.tree = app_commands.CommandTree(self)
        self.http_session = None
        self.server_tracker = None
        self.fumocam_tracker = None
        self.last_population_check = float('-inf')
        self.refresh_lock = asyncio.Lock()
        self.hop_lock = asyncio.Lock()
        self.dm_tasks = set()
        self.roster = CommunityRoster(self)
        self.register_commands()

    def register_commands(self):
        guild = discord.Object(id=self.guild_id)

        @self.tree.command(name='hop', description='Announce a Become Fumo hop.', guild=guild)
        async def hop(interaction: discord.Interaction):
            await self.create_hop(interaction, 'bf', None, announcement=True)

        @self.tree.command(name='subscribe', description='Receive private DMs whenever a hop is announced.', guild=guild)
        async def subscribe(interaction: discord.Interaction):
            await self.change_subscription(interaction, True)

        @self.tree.command(name='unsubscribe', description='Stop receiving hop DMs.', guild=guild)
        async def unsubscribe(interaction: discord.Interaction):
            await self.change_subscription(interaction, False)

        # Preserve the existing advanced game selector and optional private invitations.
        advanced = app_commands.Group(name='advanced', description='Choose a game and optional private invitees.')

        @advanced.command(name='hop', description='Invite everyone or opted-in selected people.')
        @app_commands.describe(game='bf = Become Fumo; sbf = Scuffed Become Fumo', private_users='Optional names, aliases or mentions')
        @app_commands.rename(private_users='private')
        @app_commands.choices(game=[app_commands.Choice(name='bf', value='bf'), app_commands.Choice(name='sbf', value='sbf')])
        async def advanced_hop(interaction: discord.Interaction, game: app_commands.Choice[str], private_users: Optional[str] = None):
            await self.create_hop(interaction, game.value, private_users)

        self.tree.add_command(advanced, guild=guild)
        self.roster.register_commands(self.tree, guild)

        @self.tree.error
        async def command_error(interaction, error):
            LOG.error('Command error: %s', error)
            await self.private_error(interaction, 'The command failed. Please try again.')

    async def setup_hook(self):
        self.http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12))
        self.server_tracker = PublicServerTracker(self.http_session)
        self.fumocam_tracker = FumocamTracker(self.http_session, self.server_tracker)
        self.store.expire()
        self.store.invalidate_copies()
        # Sync replaces old guild slash commands, including /add and /remove.
        await self.tree.sync(guild=discord.Object(id=self.guild_id))
        self.maintenance.start()
        self.roster.start()

    async def on_ready(self):
        LOG.info('Logged in as %s; hop channel %s', self.user, self.channel_id)
        self.roster.request_sync()

    async def on_member_join(self, member):
        if member.guild.id == self.guild_id:
            self.roster.request_sync()

    async def on_member_update(self, before, after):
        self.roster.member_updated(before, after)

    async def on_user_update(self, before, after):
        if before.name != after.name or before.global_name != after.global_name:
            self.roster.request_sync()

    async def private_error(self, interaction, text):
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True, allowed_mentions=NO_MENTIONS)
        else:
            await interaction.response.send_message(text, ephemeral=True, allowed_mentions=NO_MENTIONS)

    async def change_subscription(self, interaction, enabled):
        if (interaction.guild_id != self.guild_id or interaction.channel_id != self.channel_id
                or not isinstance(interaction.user, discord.Member) or interaction.user.bot):
            await self.private_error(interaction, f'Use this command in <#{self.channel_id}>.')
            return
        self.alerts.subscribe(self.guild_id, interaction.user.id, enabled)
        if enabled:
            text = 'Subscribed. You will receive a DM for each public hop if your Discord DM settings permit it. Use /unsubscribe to stop.'
        else:
            text = 'Unsubscribed. You will no longer receive hop DMs.'
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=NO_MENTIONS)

    async def on_member_remove(self, member):
        if member.guild.id == self.guild_id:
            self.alerts.subscribe(self.guild_id, member.id, False)
            self.roster.member_left(member)

    async def target_channel(self, *, hop=False, channel_id=None):
        channel_id = self.channel_id if channel_id is None else channel_id
        channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != self.guild_id:
            raise SessionError('The configured announcement channel is invalid.' if channel_id == ANNOUNCEMENT_CHANNEL_ID else 'The configured general channel is invalid.')
        permissions = channel.permissions_for(channel.guild.me)
        needed = ['view_channel', 'send_messages']
        if hop:
            needed += ['read_message_history', 'mention_everyone']
        missing = [name for name in needed if not getattr(permissions, name)]
        if missing:
            raise SessionError('Missing permissions: ' + ', '.join(missing))
        return channel

    async def update_population(self, session):
        if self.server_tracker is None:
            return
        try:
            game = self.config['games'][session['game']]
            if session['game'] == 'bf':
                population = await self.fumocam_tracker.population(game)
            else:
                population = await self.server_tracker.population(session.get('join_url'))
        except (ServerUnavailable, ValueError, TypeError, KeyError):
            population = {'status': 'unavailable', 'players': None, 'capacity': None}
        self.store.set_population(session['id'], population)

    def active_public_session(self):
        self.store.expire()
        sessions = [session for session in self.store.all()
                    if not session['locked'] and session['recipients'] is None
                    and session['guild_id'] == str(self.guild_id)
                    and self.public_copies(session['id'])]
        return max(sessions, key=lambda session: session['created_at'], default=None)

    def baseline_milestones(self, session):
        population = session.get('population') or {}
        if population.get('status') == 'live':
            self.alerts.baseline(session['id'], population.get('players'))

    async def announce_milestones(self, session):
        if (session['game'] != 'bf' or session['recipients'] is not None
                or session['locked'] or time.time() >= session['expires_at']):
            return
        population = session.get('population') or {}
        if population.get('status') != 'live':
            return
        players = population.get('players')
        milestone = self.alerts.milestone(session['id'], players)
        if milestone is None:
            return
        channel = await self.target_channel()
        # The session may have expired while awaiting Discord.
        current = self.active_public_session()
        if current is None or current['id'] != session['id']:
            return
        await channel.send(milestone_message(players), allowed_mentions=NO_MENTIONS)
        self.alerts.mark_milestone(session['id'], milestone)

    def queue_dms(self, session, guild, public_url=None, selected=None):
        ids = self.alerts.subscribers(self.guild_id)
        if selected is not None:
            ids = [uid for uid in ids if uid in selected]
        if not ids:
            return 0
        task = asyncio.create_task(self.send_dms(session, guild, ids, public_url))
        self.dm_tasks.add(task)
        task.add_done_callback(self.dm_tasks.discard)
        return len(ids)

    async def send_dms(self, session, guild, ids, public_url):
        delivered = 0
        for uid in ids:
            # Recheck consent immediately before sending, and never retry blocked DMs.
            if not self.alerts.subscribed(self.guild_id, uid):
                continue
            try:
                member = guild.get_member(uid) or await guild.fetch_member(uid)
                if member.bot or not self.alerts.subscribed(self.guild_id, uid):
                    continue
                await member.send(view=SessionView(self, session, dm=True, public_url=public_url), allowed_mentions=NO_MENTIONS)
                delivered += 1
            except discord.HTTPException as exc:
                LOG.info('Hop DM unavailable: HTTP %s', exc.status)
            await asyncio.sleep(1)
        LOG.info('Hop DM delivery: %s/%s opted-in members', delivered, len(ids))

    async def create_hop(self, interaction, game_key, private_text, *, announcement=False):
        if (interaction.guild_id != self.guild_id or interaction.channel_id != self.channel_id
                or not isinstance(interaction.user, discord.Member)):
            await self.private_error(interaction, f'Use this command in <#{self.channel_id}>.')
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.hop_lock:
            await self.create_hop_locked(interaction, game_key, private_text, announcement=announcement)

    async def create_hop_locked(self, interaction, game_key, private_text, *, announcement=False):
        session = None
        cooldown_key = None
        delivered = False
        try:
            if announcement:
                channel = await self.target_channel(hop=True, channel_id=ANNOUNCEMENT_CHANNEL_ID)
            else:
                channel = await self.target_channel(hop=private_text is None)
            guild = interaction.guild
            selected = None
            if private_text is not None:
                if not guild.chunked:
                    await guild.chunk(cache=True)
                members = resolve_recipients(private_text, guild.members, self.config['aliases'], interaction.user, self.config['max_private_recipients'])
                selected = {member.id for member in members if not member.bot and self.alerts.subscribed(self.guild_id, member.id)}
                if not selected:
                    raise SessionError('No selected members have opted into hop DMs.')
                key = f'private:{self.guild_id}:{interaction.user.id}'
                cooldown = max(60, self.config['private_cooldown_seconds'])
                self.store.reserve_cooldown(key, cooldown)
                cooldown_key = key
            else:
                active = self.active_public_session()
                if active is not None:
                    raise SessionError(f'A hop is already open. You can start another <t:{int(active["expires_at"])}:R>.')
            game = self.config['games'][game_key]
            if game_key == 'bf':
                url, note = None, 'Tracking Fumocam’s public server, or the busiest public server if unavailable.'
            else:
                try:
                    url, note = await resolve_server(game, self.http_session)
                except ServerUnavailable as exc:
                    url, note = None, str(exc)
            session = self.store.create(self.guild_id, game_key, game['name'], interaction.user.id,
                                        interaction.user.display_name, sorted(map(str, selected)) if selected is not None else None, url, note)
            await self.update_population(session)
            session = self.store.get(session['id'])
            if selected is not None:
                count = self.queue_dms(session, guild, selected=selected)
                delivered = True
                await interaction.edit_original_response(content=f'Private hop queued for {count} opted-in members.', allowed_mentions=NO_MENTIONS)
                return
            self.baseline_milestones(session)
            message = await channel.send(view=SessionView(self, session), allowed_mentions=discord.AllowedMentions(everyone=True, users=False, roles=False, replied_user=False))
            delivered = True
            self.store.add_copy(session['id'], message.channel.id, message.id, session['revision'])
            for previous in self.store.all():
                if (previous['id'] != session['id'] and previous['recipients'] is None
                        and previous['guild_id'] == str(self.guild_id) and not previous['locked']
                        and previous['created_at'] <= session['created_at']):
                    self.store.finish(previous['id'])
            count = self.queue_dms(session, guild, public_url=message.jump_url)
            await interaction.edit_original_response(content=f'Hop posted. DMs queued for {count} subscribed members.', allowed_mentions=NO_MENTIONS)
        except (SessionError, discord.HTTPException) as exc:
            if not delivered:
                if session:
                    self.store.delete(session['id'])
                if cooldown_key:
                    self.store.release_cooldown(cooldown_key)
            await interaction.edit_original_response(content=str(exc), allowed_mentions=NO_MENTIONS)

    def public_copies(self, sid):
        return [copy for copy in self.store.copies(sid) if copy['channel_id'] in (str(self.channel_id), str(ANNOUNCEMENT_CHANNEL_ID))]

    async def refresh(self, sid):
        async with self.refresh_lock:
            session = self.store.get(sid)
            for copy in self.public_copies(sid):
                if copy['revision'] >= session['revision']:
                    continue
                try:
                    channel = await self.target_channel(channel_id=int(copy['channel_id']))
                    message = channel.get_partial_message(int(copy['message_id']))
                    await message.edit(content=None, embeds=[], attachments=[], view=SessionView(self, session), allowed_mentions=NO_MENTIONS)
                    self.store.mark_copy(copy['message_id'], session['revision'])
                except discord.NotFound:
                    self.store.remove_copy(copy['message_id'])
                except discord.HTTPException as exc:
                    LOG.warning('Card update deferred: %s', exc.status)

    @tasks.loop(seconds=5)
    async def maintenance(self):
        try:
            self.store.expire()
            if time.monotonic() - self.last_population_check >= 30:
                self.last_population_check = time.monotonic()
                active = self.active_public_session()
                if active is not None:
                    # Seed older sessions from their last known count on migration.
                    self.baseline_milestones(active)
                    await self.update_population(active)
                    self.store.expire()
                    current = self.store.get(active['id'])
                    if not current['locked']:
                        try:
                            await self.announce_milestones(current)
                        except (SessionError, discord.HTTPException):
                            LOG.exception('Milestone announcement failed.')
            for session in self.store.all():
                if any(copy['revision'] < session['revision'] for copy in self.public_copies(session['id'])):
                    await self.refresh(session['id'])
        except Exception:
            LOG.exception('Maintenance failed.')

    @maintenance.before_loop
    async def before_maintenance(self):
        await self.wait_until_ready()

    async def close(self):
        self.maintenance.cancel()
        await self.roster.close()
        for task in list(self.dm_tasks):
            task.cancel()
        if self.dm_tasks:
            await asyncio.gather(*self.dm_tasks, return_exceptions=True)
        if self.http_session:
            await self.http_session.close()
        await super().close()


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    config = load_config()
    if args.check:
        print('Configuration is valid.')
        return
    token, guild_id, _ = credentials()
    directory = Path(os.getenv('DATA_DIR', str(ROOT / 'data')))
    store = Store(directory / 'attendance.sqlite3')
    bot = HopBot(config, guild_id, GENERAL_CHANNEL_ID, store)
    try:
        bot.run(token, log_handler=None)
    finally:
        store.close()


if __name__ == '__main__':
    main()
