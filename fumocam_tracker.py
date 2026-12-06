"""Prefer Fumocam's public instance, otherwise the busiest public server."""
import os
from roblox import ServerUnavailable, get_json


class FumocamTracker:
    def __init__(self, http, public_tracker):
        self.http = http
        self.public_tracker = public_tracker
        self.cached_user_id = None

    async def user_id(self, game):
        configured = os.getenv('FUMOCAM_USER_ID') or game.get('fumocam_user_id')
        if configured:
            if not str(configured).isdigit() or int(configured) <= 0:
                raise ServerUnavailable('Invalid FUMOCAM_USER_ID.')
            return int(configured)
        if self.cached_user_id is not None:
            return self.cached_user_id
        username = os.getenv('FUMOCAM_USERNAME', 'Fumocam').strip()
        data = await get_json(self.http, 'https://users.roblox.com/v1/usernames/users',
                              method='POST', json={'usernames': [username], 'excludeBannedUsers': True})
        matches = [u for u in data.get('data', [])
                   if str(u.get('name', '')).casefold() == username.casefold()
                   and type(u.get('id')) is int and u['id'] > 0]
        if len(matches) != 1:
            raise ServerUnavailable('Fumocam username not found. Configure FUMOCAM_USER_ID.')
        self.cached_user_id = matches[0]['id']
        return self.cached_user_id

    async def preferred_server(self, game):
        """Return (place ID, instance ID) only when presence identifies the game."""
        try:
            uid = await self.user_id(game)
            data = await get_json(self.http, 'https://presence.roblox.com/v1/presence/users',
                                  method='POST', json={'userIds': [uid]})
            presence = next((p for p in data.get('userPresences', []) if p.get('userId') == uid), None)
            if not presence or presence.get('userPresenceType') != 2:
                return None
            place = game['place_id']
            if place not in (presence.get('placeId'), presence.get('rootPlaceId')):
                return None
            actual_place = presence.get('placeId')
            instance = presence.get('gameId')
            if type(actual_place) is int and actual_place > 0 and isinstance(instance, str) and instance:
                return actual_place, instance
        except (ServerUnavailable, ValueError, TypeError, KeyError, AttributeError):
            # Presence can be private, offline, rate-limited or unavailable.
            pass
        return None

    @staticmethod
    def live_population(server):
        players = server.get('playing')
        capacity = server.get('maxPlayers')
        if type(players) is not int or players < 0:
            raise ServerUnavailable('Invalid public server population.')
        if type(capacity) is not int or capacity <= 0 or capacity < players:
            capacity = None
        return {'status': 'live', 'players': players, 'capacity': capacity}

    async def population(self, game):
        place = game['place_id']
        preferred = await self.preferred_server(game)
        if preferred is not None:
            actual_place, instance = preferred
            try:
                servers = await self.public_tracker.servers(actual_place)
                if instance in servers:
                    return self.live_population(servers[instance])
            except ServerUnavailable:
                if actual_place == place:
                    # No valid public-server list to fall back to for this place.
                    raise
        # No confirmed Fumocam instance: use one server, never sum populations.
        servers = await self.public_tracker.servers(place)
        if not servers:
            return {'status': 'offline', 'players': None, 'capacity': None}
        # Stable instance-ID tiebreaker avoids switching on equal counts.
        _, server = min(servers.items(), key=lambda item: (-item[1]['playing'], item[0]))
        return self.live_population(server)
