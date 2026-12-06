"""Persistent opt-in DM subscriptions and population milestones."""
MILESTONES = (5, 8, 13, 18, 24, 28, 32, 36, 38, 42, 45, *range(49, 100, 4), 100)


def crossed_milestone(players, previous):
    """Return the highest newly crossed milestone, not an invented player count."""
    if not isinstance(players, int) or isinstance(players, bool) or players < 0:
        return None
    return max((n for n in MILESTONES if previous < n <= players), default=None)



def milestone_message(players):
    """Keep the announcement ceiling at 100 without understating the count."""
    return '100+ players active!' if players > MILESTONES[-1] else f'{players} players active!'


class HopAlerts:
    def __init__(self, db):
        self.db = db
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS hop_dm_subscriptions (
                guild_id TEXT NOT NULL, user_id TEXT NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS hop_alert_state (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
        ''')

    def get(self, key, default=None):
        row = self.db.execute('SELECT value FROM hop_alert_state WHERE key=?', (key,)).fetchone()
        return row[0] if row else default

    def set(self, key, value):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO hop_alert_state VALUES (?, ?)', (key, str(value)))

    def subscribe(self, guild_id, user_id, enabled):
        args = (str(guild_id), str(user_id))
        with self.db:
            if enabled:
                self.db.execute('INSERT OR IGNORE INTO hop_dm_subscriptions VALUES (?, ?)', args)
            else:
                self.db.execute('DELETE FROM hop_dm_subscriptions WHERE guild_id=? AND user_id=?', args)

    def subscribed(self, guild_id, user_id):
        return self.db.execute('SELECT 1 FROM hop_dm_subscriptions WHERE guild_id=? AND user_id=?', (str(guild_id), str(user_id))).fetchone() is not None

    def subscribers(self, guild_id):
        return [int(row[0]) for row in self.db.execute('SELECT user_id FROM hop_dm_subscriptions WHERE guild_id=? ORDER BY user_id', (str(guild_id),))]

    def baseline(self, session_id, players):
        """Record initial population once; initial card is already an announcement."""
        if not isinstance(players, int) or isinstance(players, bool) or players < 0:
            return
        key = 'session_population:' + session_id
        if self.get(key) is None:
            self.set(key, crossed_milestone(players, 0) or 0)

    def milestone(self, session_id, players):
        if not isinstance(players, int) or isinstance(players, bool) or players < 0:
            return None
        key = 'session_population:' + session_id
        previous = self.get(key)
        if previous is None:
            self.baseline(session_id, players)
            return None
        return crossed_milestone(players, int(previous))

    def mark_milestone(self, session_id, milestone):
        key = 'session_population:' + session_id
        self.set(key, max(int(self.get(key, '0')), milestone))
