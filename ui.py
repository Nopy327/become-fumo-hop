import time
import discord


def safe_name(name):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(name)))[:100]


def population_text(session):
    population = session.get('population') or {}
    status = population.get('status')
    players = population.get('players')
    if status == 'live' and players is not None:
        capacity = population.get('capacity')
        count = f'{players} / {capacity}' if capacity else str(players)
        return f'## IN-GAME PLAYERS\n# {count}'
    if status == 'offline':
        return '## IN-GAME PLAYERS\n**Server offline**'
    return '## IN-GAME PLAYERS\n**Unavailable**'


def avatar_url(bot, session):
    user_id = int(session['host_id'])
    guild = bot.get_guild(int(session['guild_id']))
    member = guild.get_member(user_id) if guild else None
    user = member or bot.get_user(user_id)
    if user:
        return str(user.display_avatar.url)
    return f'https://cdn.discordapp.com/embed/avatars/{(user_id >> 22) % 6}.png'


class SessionView(discord.ui.LayoutView):
    def __init__(self, bot, session, *, dm=False, public_url=None):
        super().__init__(timeout=None)
        closed = session['locked'] or time.time() >= session['expires_at']
        public = session['recipients'] is None and not dm
        if public and not closed:
            self.add_item(discord.ui.TextDisplay('@everyone'))
        appearance = bot.config['appearance']
        card = discord.ui.Container(accent_color=int(appearance['color'].lstrip('#'), 16))
        title = appearance['title'].format(game=session['game_name'])[:256]
        state = 'CLOSED' if closed else 'OPEN'
        card.add_item(discord.ui.Section(
            discord.ui.TextDisplay(f'# {title}\n-# {state}'),
            accessory=discord.ui.Thumbnail(avatar_url(bot, session), description='Host profile picture')))
        card.add_item(discord.ui.TextDisplay(population_text(session)))
        if dm and public_url:
            card.add_item(discord.ui.TextDisplay(f'[View the live hop announcement]({public_url})'))
        self.add_item(card)
