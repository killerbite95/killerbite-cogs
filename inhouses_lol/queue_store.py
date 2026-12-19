"""Persistent inhouse queues and atomic ready-check reservations."""

import json
import logging
import sqlite3
import time
from itertools import combinations, permutations
from contextlib import contextmanager
from pathlib import Path
from .queue_schedule import schedule_open, validate_schedule

LANES = ("top", "jungle", "mid", "adc", "support")
log = logging.getLogger("red.killerbite-cogs.inhouses_lol.queue")


class QueueError(ValueError):
    pass


def balance_teams(lineup, entries, ratings):
    """Keep selected players, balancing team gap against role preferences.

    Each preference penalty costs the equivalent of a 200-MMR average team
    gap, so small rating differences do not displace a preferred role.
    """
    players = {entry["user_id"]: entry for entry in entries}
    ids = sorted(player["user_id"] for player in lineup)

    def assign(members):
        best = None
        for lanes in permutations(LANES):
            cost = 0
            for user_id, lane in zip(members, lanes):
                p = players[user_id]
                penalty = 0 if lane == p["primary_lane"] else 1 if lane == p["secondary_lane"] else 2 if p["fill"] else None
                if penalty is None:
                    break
                cost += penalty
            else:
                candidate = (cost, lanes)
                if best is None or candidate < best:
                    best = candidate
        return best

    best = None
    all_ids = set(ids)
    for selected in combinations(ids[1:], 4):
        a = (ids[0],) + selected
        aset = set(a)
        if any(players[user_id]["duo_id"] and players[user_id]["duo_id"] not in aset for user_id in a):
            continue
        b = tuple(sorted(all_ids - aset))
        if any(players[user_id]["duo_id"] and players[user_id]["duo_id"] not in b for user_id in b):
            continue
        a_roles, b_roles = assign(a), assign(b)
        if not a_roles or not b_roles:
            continue
        diff = abs(sum(ratings[user_id] for user_id in a) - sum(ratings[user_id] for user_id in b))
        role_cost = a_roles[0] + b_roles[0]
        candidate = (role_cost * 200 + diff / 5, role_cost, diff, a, b, a_roles[1], b_roles[1])
        if best is None or candidate < best:
            best = candidate
    if best is None:
        return lineup
    return ([{"user_id": uid, "side": "a", "lane": lane} for uid, lane in zip(best[3], best[5])] +
            [{"user_id": uid, "side": "b", "lane": lane} for uid, lane in zip(best[4], best[6])])


def build_teams(entries):
    """Prioritize older compatible players, then minimize position penalties."""
    entries = sorted(entries, key=lambda e: (e["joined_at"], e["user_id"]))
    by_id = {p["user_id"]: p for p in entries}
    units, visited = [], set()
    for player in entries:
        uid, partner = player["user_id"], player.get("duo_id")
        if uid in visited:
            continue
        if partner:
            other = by_id.get(partner)
            if not other or other.get("duo_id") != uid:
                continue
            units.append((player, other))
            visited.update((uid, partner))
        else:
            units.append((player,))
            visited.add(uid)

    def options(player, mask, fixed_side=None):
        for side_index, side in enumerate(("a", "b")):
            if fixed_side is not None and side != fixed_side:
                continue
            for lane_index, lane in enumerate(LANES):
                bit = 1 << (side_index * 5 + lane_index)
                if mask & bit:
                    continue
                penalty = 0 if lane == player["primary_lane"] else 1 if lane == player["secondary_lane"] else 2 if player["fill"] else None
                if penalty is not None:
                    yield penalty, bit, side, lane

    # No match can use more than ten equivalent units. Keep the oldest of
    # each preference signature to bound the search without losing coverage.
    counts, bounded = {}, []
    for index, unit in enumerate(units):
        signature = tuple(sorted((p["primary_lane"] or "", p["secondary_lane"] or "", bool(p["fill"])) for p in unit))
        counts[signature] = counts.get(signature, 0) + 1
        if counts[signature] <= 10:
            bounded.append((index, unit))
    states = {0: ((), 0, ())}
    for index, unit in bounded:
        updated = dict(states)
        for mask, (chosen, cost, lineup) in states.items():
            for penalty, bit, side, lane in options(unit[0], mask):
                first = (unit[0]["user_id"], side, lane)
                choices = [(bit, penalty, (first,))]
                if len(unit) == 2:
                    choices = [(bit | bit2, penalty + cost2, (first, (unit[1]["user_id"], side2, lane2))) for cost2, bit2, side2, lane2 in options(unit[1], mask | bit, side)]
                for bits, extra, players in choices:
                    candidate = (chosen + (index,), cost + extra, lineup + players)
                    existing = updated.get(mask | bits)
                    if existing is None or candidate[:2] < existing[:2]:
                        updated[mask | bits] = candidate
        states = updated
    result = states.get(1023)
    return [{"user_id": user_id, "side": side, "lane": lane} for user_id, side, lane in result[2]] if result else None


class QueueStore:
    def __init__(self, path, match_create=None, ratings=None, moderation=None, seasons=None, voice=None):
        self.path = Path(path)
        self.match_create = match_create
        self.ratings = ratings
        self.moderation = moderation
        self.seasons = seasons
        self.voice = voice

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS inhouse_schema(version INTEGER NOT NULL)")
            row = db.execute("SELECT version FROM inhouse_schema").fetchone()
            version = row[0] if row else 0
            if version > 12:
                raise QueueError("Queue schema is newer than this cog")
            if not version:
                for sql in (
                    "CREATE TABLE inhouse_queues(id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,name TEXT NOT NULL,channel_id INTEGER NOT NULL,message_id INTEGER,ready_seconds INTEGER NOT NULL DEFAULT 120 CHECK(ready_seconds BETWEEN 30 AND 1800),enabled INTEGER NOT NULL DEFAULT 1,test_mode INTEGER NOT NULL DEFAULT 0,UNIQUE(guild_id,id))",
                    "CREATE TABLE inhouse_entries(queue_id INTEGER NOT NULL,guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,primary_lane TEXT,secondary_lane TEXT,fill INTEGER NOT NULL DEFAULT 0,joined_at INTEGER NOT NULL,duo_id INTEGER,PRIMARY KEY(guild_id,user_id),FOREIGN KEY(guild_id,queue_id) REFERENCES inhouse_queues(guild_id,id))",
                    "CREATE TABLE inhouse_duo_invites(id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,queue_id INTEGER NOT NULL,inviter INTEGER NOT NULL,invitee INTEGER NOT NULL,status TEXT NOT NULL CHECK(status IN ('pending','accepted','declined','expired')),created_at INTEGER NOT NULL,FOREIGN KEY(guild_id,queue_id) REFERENCES inhouse_queues(guild_id,id))",
                    "CREATE TABLE inhouse_reservations(id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,queue_id INTEGER NOT NULL,status TEXT NOT NULL CHECK(status IN ('ready','cancelled','started')),expires_at INTEGER NOT NULL,match_id INTEGER,notice_channel_id INTEGER,notice_message_id INTEGER,FOREIGN KEY(guild_id,queue_id) REFERENCES inhouse_queues(guild_id,id),FOREIGN KEY(guild_id,match_id) REFERENCES match_games(guild_id,id),UNIQUE(guild_id,id))",
                    "CREATE TABLE inhouse_reservation_players(reservation_id INTEGER NOT NULL,guild_id INTEGER NOT NULL,user_id INTEGER,side TEXT NOT NULL,lane TEXT NOT NULL,primary_lane TEXT,secondary_lane TEXT,fill INTEGER NOT NULL,joined_at INTEGER NOT NULL,duo_id INTEGER,confirmed INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(reservation_id,side,lane),UNIQUE(reservation_id,user_id),FOREIGN KEY(guild_id,reservation_id) REFERENCES inhouse_reservations(guild_id,id))",
                    "CREATE TABLE inhouse_active_players(guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,reservation_id INTEGER NOT NULL,PRIMARY KEY(guild_id,user_id),FOREIGN KEY(guild_id,reservation_id) REFERENCES inhouse_reservations(guild_id,id))",
                ):
                    db.execute(sql)
                db.execute("INSERT INTO inhouse_schema VALUES(1)")
                version = 1
            if version == 1:
                db.execute("ALTER TABLE inhouse_duo_invites ADD COLUMN notice_message_id INTEGER")
                db.execute("ALTER TABLE inhouse_reservations ADD COLUMN lobby_thread_id INTEGER")
                db.execute("UPDATE inhouse_schema SET version=2")
                version = 2
            if version == 2:
                db.execute("ALTER TABLE inhouse_reservations ADD COLUMN lobby_message_id INTEGER")
                db.execute("UPDATE inhouse_schema SET version=3")
                version = 3
            if version == 3:
                db.execute("ALTER TABLE inhouse_reservations ADD COLUMN rating_scope_id INTEGER")
                db.execute("ALTER TABLE inhouse_reservations ADD COLUMN rating_rule_id INTEGER")
                db.execute("UPDATE inhouse_schema SET version=4")
                version = 4
            if version == 4:
                db.execute("ALTER TABLE inhouse_queues ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0,1))")
                db.execute("UPDATE inhouse_schema SET version=5")
                version = 5
            if version == 5:
                for name in ("allow_duo", "allow_fill", "allow_secondary"):
                    db.execute(f"ALTER TABLE inhouse_queues ADD COLUMN {name} INTEGER NOT NULL DEFAULT 1 CHECK({name} IN (0,1))")
                db.execute("UPDATE inhouse_schema SET version=6")
                version = 6
            if version == 6:
                db.execute("ALTER TABLE inhouse_queues ADD COLUMN min_mmr INTEGER CHECK(min_mmr IS NULL OR min_mmr BETWEEN 0 AND 99999)")
                db.execute("ALTER TABLE inhouse_queues ADD COLUMN max_mmr INTEGER CHECK(max_mmr IS NULL OR max_mmr BETWEEN 0 AND 99999)")
                db.execute("UPDATE inhouse_schema SET version=7")
                version = 7
            if version == 7:
                db.execute("CREATE TABLE inhouse_queue_schedule(guild_id INTEGER NOT NULL,queue_id INTEGER NOT NULL,weekdays INTEGER NOT NULL CHECK(weekdays BETWEEN 1 AND 127),start_minute INTEGER NOT NULL CHECK(start_minute BETWEEN 0 AND 1439),end_minute INTEGER NOT NULL CHECK(end_minute BETWEEN 0 AND 1439),timezone TEXT NOT NULL,PRIMARY KEY(guild_id,queue_id),FOREIGN KEY(guild_id,queue_id) REFERENCES inhouse_queues(guild_id,id))")
                db.execute("UPDATE inhouse_schema SET version=8")
                version = 8
            if version == 8:
                db.execute("CREATE TABLE inhouse_queue_roles(guild_id INTEGER NOT NULL,queue_id INTEGER NOT NULL,scope TEXT NOT NULL CHECK(scope IN ('queue','top','jungle','mid','adc','support')),role_id INTEGER NOT NULL CHECK(role_id>0),PRIMARY KEY(guild_id,queue_id,scope),FOREIGN KEY(guild_id,queue_id) REFERENCES inhouse_queues(guild_id,id))")
                db.execute("UPDATE inhouse_schema SET version=9")
                version = 9
            if version == 9:
                db.execute("ALTER TABLE inhouse_queues ADD COLUMN lobby_info TEXT NOT NULL DEFAULT ''")
                db.execute("ALTER TABLE inhouse_reservations ADD COLUMN lobby_info TEXT NOT NULL DEFAULT ''")
                db.execute("UPDATE inhouse_schema SET version=10")
                version = 10
            if version == 10:
                db.execute("ALTER TABLE inhouse_queues ADD COLUMN suspended INTEGER NOT NULL DEFAULT 0 CHECK(suspended IN (0,1))")
                db.execute("UPDATE inhouse_schema SET version=11")
                version = 11
            if version == 11:
                db.execute("ALTER TABLE inhouse_queues ADD COLUMN config_revision INTEGER NOT NULL DEFAULT 0")
                db.execute("UPDATE inhouse_schema SET version=12")

    @staticmethod
    def _queue(db, guild_id, queue_id):
        row = db.execute("SELECT * FROM inhouse_queues WHERE guild_id=? AND id=? AND deleted=0", (guild_id, queue_id)).fetchone()
        if not row:
            raise QueueError("Queue not found")
        return row

    @classmethod
    def _configuration_queue(cls, db, guild_id, queue_id, expected_revision):
        queue = cls._queue(db, guild_id, queue_id)
        if expected_revision is not None and queue['config_revision'] != expected_revision:
            raise QueueError("Queue settings changed; refresh the panel")
        return queue

    @staticmethod
    def _bump_configuration(db, guild_id, queue_id):
        db.execute("UPDATE inhouse_queues SET config_revision=config_revision+1 WHERE guild_id=? AND id=?", (guild_id, queue_id))

    @staticmethod
    def _release_finished(db, guild_id):
        db.execute("DELETE FROM inhouse_active_players WHERE guild_id=? AND reservation_id IN (SELECT r.id FROM inhouse_reservations r JOIN match_games g ON g.id=r.match_id AND g.guild_id=r.guild_id WHERE r.guild_id=? AND g.status IN ('finished','void'))", (guild_id, guild_id))

    def create_queue(self, guild_id, name, channel_id, ready_seconds=120, test_mode=False, actor_id=None, allow_duo=True, allow_fill=True, allow_secondary=True):
        name = name.strip()
        if not name or len(name) > 80 or not 30 <= int(ready_seconds) <= 1800 or any(not isinstance(value, bool) for value in (allow_duo, allow_fill, allow_secondary)):
            raise QueueError("Invalid queue settings")
        with self.transaction() as db:
            queue_id = db.execute("INSERT INTO inhouse_queues(guild_id,name,channel_id,ready_seconds,test_mode,allow_duo,allow_fill,allow_secondary) VALUES(?,?,?,?,?,?,?,?)", (guild_id, name, channel_id, ready_seconds, int(test_mode), int(allow_duo), int(allow_fill), int(allow_secondary))).lastrowid
            if actor_id is not None:
                db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'queue_create',?,?)", (guild_id, actor_id, str(queue_id), int(time.time())))
            return queue_id

    def set_message(self, guild_id, queue_id, message_id):
        with self.transaction() as db:
            self._queue(db, guild_id, queue_id)
            db.execute("UPDATE inhouse_queues SET message_id=? WHERE guild_id=? AND id=?", (message_id, guild_id, queue_id))

    def restore_message(self, guild_id, queue_id, expected_channel_id, expected_message_id, message_id):
        with self.transaction() as db:
            changed = db.execute("UPDATE inhouse_queues SET message_id=? WHERE guild_id=? AND id=? AND deleted=0 AND channel_id=? AND message_id IS ?", (message_id, guild_id, queue_id, expected_channel_id, expected_message_id))
            if not changed.rowcount:
                raise QueueError("Queue changed during recovery; retry")

    def move_message(self, guild_id, queue_id, old_channel_id, old_message_id, channel_id, message_id, actor_id):
        with self.transaction() as db:
            changed = db.execute("UPDATE inhouse_queues SET channel_id=?,message_id=? WHERE guild_id=? AND id=? AND channel_id=? AND message_id IS ? AND deleted=0", (channel_id, message_id, guild_id, queue_id, old_channel_id, old_message_id))
            if not changed.rowcount:
                raise QueueError("Queue changed during recovery; retry")
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'queue_channel',?,?)", (guild_id, actor_id, json.dumps({"queue_id": queue_id, "channel_id": channel_id}), int(time.time())))

    def get_queue(self, guild_id, queue_id):
        with self.transaction() as db:
            queue = dict(self._queue(db, guild_id, queue_id))
            queue["entries"] = [dict(row) for row in db.execute("SELECT * FROM inhouse_entries WHERE guild_id=? AND queue_id=? ORDER BY joined_at,user_id", (guild_id, queue_id))]
            queue['ready_count'] = db.execute("SELECT COUNT(*) FROM inhouse_reservations WHERE guild_id=? AND queue_id=? AND status='ready'", (guild_id, queue_id)).fetchone()[0]
            schedule = db.execute("SELECT * FROM inhouse_queue_schedule WHERE guild_id=? AND queue_id=?", (guild_id, queue_id)).fetchone()
            queue["schedule"] = dict(schedule) if schedule else None
            queue["schedule_open"] = schedule_open(queue["schedule"], time.time())
            queue["role_rules"] = {row['scope']: row['role_id'] for row in db.execute("SELECT scope,role_id FROM inhouse_queue_roles WHERE guild_id=? AND queue_id=?", (guild_id, queue_id))}
            return queue

    def queue_by_message(self, guild_id, message_id):
        with self.transaction() as db:
            row = db.execute("SELECT id FROM inhouse_queues WHERE guild_id=? AND message_id=? AND deleted=0", (guild_id, message_id)).fetchone()
            return row[0] if row else None

    def list_queues(self, guild_id):
        with self.transaction() as db:
            rows = db.execute("SELECT q.*,(SELECT COUNT(*) FROM inhouse_entries e WHERE e.guild_id=q.guild_id AND e.queue_id=q.id) AS waiting_count FROM inhouse_queues q WHERE q.guild_id=? AND q.deleted=0 ORDER BY q.id", (guild_id,)).fetchall()
            now = time.time()
            return [{**dict(row), "schedule_open": self._schedule_open(db, guild_id, row["id"], now)} for row in rows]

    def queues_ready_to_match(self):
        with self.transaction() as db:
            rows = db.execute(
                "SELECT q.guild_id,q.id FROM inhouse_queues q JOIN inhouse_entries e "
                "ON e.guild_id=q.guild_id AND e.queue_id=q.id WHERE q.enabled=1 AND q.suspended=0 AND q.deleted=0 "
                "GROUP BY q.guild_id,q.id HAVING COUNT(*)>=10").fetchall()
            now = time.time()
            return [dict(row) for row in rows if self._schedule_open(db, row["guild_id"], row["id"], now)]

    @staticmethod
    def _schedule_open(db, guild_id, queue_id, now):
        row = db.execute("SELECT * FROM inhouse_queue_schedule WHERE guild_id=? AND queue_id=?", (guild_id, queue_id)).fetchone()
        return schedule_open(dict(row) if row else None, now)

    def scheduled_states(self, guild_id, now=None):
        now = time.time() if now is None else now
        with self.transaction() as db:
            rows = db.execute("SELECT s.* FROM inhouse_queue_schedule s JOIN inhouse_queues q ON q.guild_id=s.guild_id AND q.id=s.queue_id WHERE s.guild_id=? AND q.deleted=0", (guild_id,)).fetchall()
            return {row["queue_id"]: schedule_open(dict(row), now) for row in rows}

    def set_schedule(self, guild_id, queue_id, weekdays, start_minute, end_minute, timezone, actor_id, expected_revision=None):
        if weekdays is not None:
            try:
                validate_schedule(weekdays, start_minute, end_minute, timezone)
            except ValueError as exc:
                raise QueueError(str(exc)) from None
        with self.transaction() as db:
            self._configuration_queue(db, guild_id, queue_id, expected_revision)
            if weekdays is None:
                db.execute("DELETE FROM inhouse_queue_schedule WHERE guild_id=? AND queue_id=?", (guild_id, queue_id))
            else:
                db.execute("INSERT INTO inhouse_queue_schedule VALUES(?,?,?,?,?,?) ON CONFLICT(guild_id,queue_id) DO UPDATE SET weekdays=excluded.weekdays,start_minute=excluded.start_minute,end_minute=excluded.end_minute,timezone=excluded.timezone", (guild_id, queue_id, weekdays, start_minute, end_minute, timezone))
            self._bump_configuration(db, guild_id, queue_id)
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'queue_schedule',?,?)", (guild_id, actor_id, json.dumps({"queue_id": queue_id, "weekdays": weekdays, "start": start_minute, "end": end_minute, "timezone": timezone}), int(time.time())))

    def player_reservations(self, guild_id, user_id):
        """Find recoverable ready checks and matches without relying on Discord messages."""
        with self.transaction() as db:
            return [dict(row) for row in db.execute(
                "SELECT r.id,r.queue_id,r.status,r.match_id,r.lobby_thread_id,r.notice_channel_id,r.notice_message_id FROM inhouse_reservations r "
                "JOIN inhouse_reservation_players p ON p.reservation_id=r.id AND p.guild_id=r.guild_id "
                "LEFT JOIN match_games g ON g.id=r.match_id AND g.guild_id=r.guild_id "
                "WHERE r.guild_id=? AND p.user_id=? AND (r.status='ready' OR "
                "(r.status='started' AND g.status='playing')) ORDER BY r.id", (guild_id, user_id))]

    def queue_by_channel(self, guild_id, channel_id):
        with self.transaction() as db:
            rows = db.execute("SELECT id FROM inhouse_queues WHERE guild_id=? AND channel_id=? AND deleted=0", (guild_id, channel_id)).fetchall()
            if len(rows) != 1:
                raise QueueError("Specify a queue ID when this channel has zero or multiple queues")
            return rows[0][0]

    def configure(self, guild_id, queue_id, enabled=None, ready_seconds=None, cancel_pending=True, actor_id=None, expected_enabled=None, expected_ready_seconds=None, expected_config_revision=None):
        with self.transaction() as db:
            queue = self._queue(db, guild_id, queue_id)
            if expected_enabled is not None and bool(queue['enabled']) != expected_enabled:
                raise QueueError("Queue settings changed; refresh the panel")
            if expected_ready_seconds is not None and queue['ready_seconds'] != expected_ready_seconds:
                raise QueueError("Queue settings changed; refresh the panel")
            if expected_config_revision is not None and queue['config_revision'] != expected_config_revision:
                raise QueueError("Queue settings changed; refresh the panel")
            cancelled = []
            if ready_seconds is not None:
                if not 30 <= int(ready_seconds) <= 1800:
                    raise QueueError("Ready timeout must be between 30 and 1800 seconds")
                db.execute("UPDATE inhouse_queues SET ready_seconds=? WHERE guild_id=? AND id=?", (ready_seconds, guild_id, queue_id))
            if enabled is not None:
                db.execute("UPDATE inhouse_queues SET enabled=? WHERE guild_id=? AND id=?", (int(enabled), guild_id, queue_id))
                if not enabled and cancel_pending:
                    cancelled = [dict(row) for row in db.execute("SELECT * FROM inhouse_reservations WHERE guild_id=? AND queue_id=? AND status='ready'", (guild_id, queue_id))]
                    for reservation in cancelled:
                        self._cancel_reservation(db, reservation)
            if enabled is not None or ready_seconds is not None:
                db.execute("UPDATE inhouse_queues SET config_revision=config_revision+1 WHERE guild_id=? AND id=?", (guild_id, queue_id))
            if actor_id is not None:
                db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'queue_config',?,?)", (guild_id, actor_id, json.dumps({"queue_id": queue_id, "enabled": enabled, "ready_seconds": ready_seconds, "cancel_pending": cancel_pending}), int(time.time())))
            return cancelled

    def delete_queue(self, guild_id, queue_id, actor_id):
        """Retire a queue atomically without deleting competitive history."""
        with self.transaction() as db:
            queue = dict(self._queue(db, guild_id, queue_id))
            active = db.execute("SELECT 1 FROM inhouse_reservations r JOIN match_games g ON g.guild_id=r.guild_id AND g.id=r.match_id WHERE r.guild_id=? AND r.queue_id=? AND g.status IN ('preparing','playing') LIMIT 1", (guild_id, queue_id)).fetchone()
            if active:
                raise QueueError("Cannot delete a queue with active matches")
            ready = [dict(row) for row in db.execute("SELECT * FROM inhouse_reservations WHERE guild_id=? AND queue_id=? AND status='ready'", (guild_id, queue_id))]
            invites = [dict(row) for row in db.execute("SELECT * FROM inhouse_duo_invites WHERE guild_id=? AND queue_id=? AND status='pending'", (guild_id, queue_id))]
            for reservation in ready:
                self._cancel_reservation(db, reservation)
            db.execute("DELETE FROM inhouse_entries WHERE guild_id=? AND queue_id=?", (guild_id, queue_id))
            db.execute("UPDATE inhouse_duo_invites SET status='expired' WHERE guild_id=? AND queue_id=? AND status='pending'", (guild_id, queue_id))
            db.execute("UPDATE inhouse_queues SET enabled=0,deleted=1 WHERE guild_id=? AND id=?", (guild_id, queue_id))
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'queue_delete',?,?)", (guild_id, actor_id, str(queue_id), int(time.time())))
            return {"queue": queue, "ready": ready, "invites": invites}

    def set_test_mode(self, guild_id, queue_id, enabled, actor_id, expected_revision=None):
        """Change test mode only when no ready check can start under stale rules."""
        with self.transaction() as db:
            queue = self._configuration_queue(db, guild_id, queue_id, expected_revision)
            if bool(queue["test_mode"]) == bool(enabled):
                return
            if db.execute("SELECT 1 FROM inhouse_reservations WHERE guild_id=? AND queue_id=? AND status='ready' LIMIT 1", (guild_id, queue_id)).fetchone():
                raise QueueError("Cannot change test mode during a ready check")
            db.execute("UPDATE inhouse_queues SET test_mode=? WHERE guild_id=? AND id=?", (int(bool(enabled)), guild_id, queue_id))
            self._bump_configuration(db, guild_id, queue_id)
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'queue_test_mode',?,?)", (guild_id, actor_id, json.dumps({"queue_id": queue_id, "enabled": bool(enabled)}), int(time.time())))

    def set_queue_feature(self, guild_id, queue_id, feature, enabled, actor_id, expected_revision=None):
        columns = {"duo": "allow_duo", "fill": "allow_fill", "secondary": "allow_secondary"}
        column = columns.get(feature)
        if column is None or not isinstance(enabled, bool):
            raise QueueError("Invalid queue setting")
        with self.transaction() as db:
            queue = self._configuration_queue(db, guild_id, queue_id, expected_revision)
            if bool(queue[column]) == enabled:
                return []
            if not enabled and db.execute("SELECT 1 FROM inhouse_reservations WHERE guild_id=? AND queue_id=? AND status='ready' LIMIT 1", (guild_id, queue_id)).fetchone():
                raise QueueError("Cannot change this option during a ready check")
            conflicts = {
                "duo": "duo_id IS NOT NULL",
                "fill": "fill=1",
                "secondary": "secondary_lane IS NOT NULL",
            }
            if not enabled and db.execute("SELECT 1 FROM inhouse_entries WHERE guild_id=? AND queue_id=? AND " + conflicts[feature] + " LIMIT 1", (guild_id, queue_id)).fetchone():
                raise QueueError("Players must update their queue preferences before disabling this option")
            expired = []
            if feature == "duo" and not enabled:
                expired = [dict(row) for row in db.execute("SELECT * FROM inhouse_duo_invites WHERE guild_id=? AND queue_id=? AND status='pending'", (guild_id, queue_id))]
                db.execute("UPDATE inhouse_duo_invites SET status='expired' WHERE guild_id=? AND queue_id=? AND status='pending'", (guild_id, queue_id))
            db.execute(f"UPDATE inhouse_queues SET {column}=? WHERE guild_id=? AND id=?", (int(enabled), guild_id, queue_id))
            self._bump_configuration(db, guild_id, queue_id)
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'queue_feature',?,?)", (guild_id, actor_id, json.dumps({"queue_id": queue_id, "feature": feature, "enabled": enabled}), int(time.time())))
            return expired

    def set_mmr_limits(self, guild_id, queue_id, minimum, maximum, actor_id, expected_revision=None):
        for value in (minimum, maximum):
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 99999):
                raise QueueError("MMR limits must be between 0 and 99999")
        if minimum is not None and maximum is not None and minimum > maximum:
            raise QueueError("Minimum MMR cannot exceed maximum MMR")
        with self.transaction() as db:
            self._configuration_queue(db, guild_id, queue_id, expected_revision)
            db.execute("UPDATE inhouse_queues SET min_mmr=?,max_mmr=? WHERE guild_id=? AND id=?", (minimum, maximum, guild_id, queue_id))
            self._bump_configuration(db, guild_id, queue_id)
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'queue_mmr_limits',?,?)", (guild_id, actor_id, json.dumps({"queue_id": queue_id, "minimum": minimum, "maximum": maximum}), int(time.time())))

    def set_required_role(self, guild_id, queue_id, scope, role_id, actor_id, expected_revision=None):
        if scope not in ('queue', *LANES) or (role_id is not None and (isinstance(role_id, bool) or not isinstance(role_id, int) or not 0 < role_id < 2**63)):
            raise QueueError("Invalid role restriction")
        with self.transaction() as db:
            self._configuration_queue(db, guild_id, queue_id, expected_revision)
            if role_id is None:
                db.execute("DELETE FROM inhouse_queue_roles WHERE guild_id=? AND queue_id=? AND scope=?", (guild_id, queue_id, scope))
            else:
                db.execute("INSERT INTO inhouse_queue_roles(guild_id,queue_id,scope,role_id) VALUES(?,?,?,?) ON CONFLICT(guild_id,queue_id,scope) DO UPDATE SET role_id=excluded.role_id", (guild_id, queue_id, scope, role_id))
            self._bump_configuration(db, guild_id, queue_id)
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'queue_role',?,?)", (guild_id, actor_id, json.dumps({'queue_id': queue_id, 'scope': scope, 'role_id': role_id}), int(time.time())))

    def set_lobby_info(self, guild_id, queue_id, text, actor_id, expected_revision=None):
        if not isinstance(text, str) or len(text.strip()) > 400:
            raise QueueError("Lobby instructions must be at most 400 characters")
        text = text.strip()
        with self.transaction() as db:
            self._configuration_queue(db, guild_id, queue_id, expected_revision)
            db.execute("UPDATE inhouse_queues SET lobby_info=? WHERE guild_id=? AND id=?", (text, guild_id, queue_id))
            self._bump_configuration(db, guild_id, queue_id)
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'queue_lobby_info',?,?)", (guild_id, actor_id, json.dumps({'queue_id': queue_id, 'configured': bool(text)}), int(time.time())))

    def set_suspended(self, guild_id, queue_id, suspended, actor_id, expected_revision=None):
        if not isinstance(suspended, bool):
            raise QueueError("Invalid queue suspension")
        with self.transaction() as db:
            self._configuration_queue(db, guild_id, queue_id, expected_revision)
            db.execute("UPDATE inhouse_queues SET suspended=?,config_revision=config_revision+1 WHERE guild_id=? AND id=?", (int(suspended), guild_id, queue_id))
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'queue_suspension',?,?)", (guild_id, actor_id, json.dumps({'queue_id': queue_id, 'suspended': suspended}), int(time.time())))

    def join(self, guild_id, queue_id, user_id, primary=None, secondary=None, fill=False, now=None, preserve_preferences=False, member_role_ids=None):
        now = int(time.time()) if now is None else int(now)
        if (primary not in LANES and not (primary is None and fill)) or (secondary is not None and (secondary not in LANES or secondary == primary)):
            raise QueueError("Invalid position preferences")
        with self.transaction() as db:
            queue = self._queue(db, guild_id, queue_id)
            if not queue["enabled"]:
                raise QueueError("Queue is closed")
            if queue["suspended"]:
                raise QueueError("Queue is suspended")
            if not self._schedule_open(db, guild_id, queue_id, now):
                raise QueueError("Queue is outside its scheduled hours")
            if self.moderation and self.moderation.blocked(db, guild_id, user_id, now):
                raise QueueError("Participation is temporarily suspended")
            if queue["min_mmr"] is not None or queue["max_mmr"] is not None:
                if self.ratings is None:
                    raise QueueError("MMR is unavailable for this queue")
                snapshot = self.ratings.matchmaking_snapshot_in_transaction(db, guild_id, queue_id, [user_id])
                mmr = snapshot["ratings"][user_id]
                if (queue["min_mmr"] is not None and mmr < queue["min_mmr"]) or (queue["max_mmr"] is not None and mmr > queue["max_mmr"]):
                    raise QueueError("Your MMR does not meet this queue's requirements")
            self._release_finished(db, guild_id)
            if db.execute("SELECT 1 FROM inhouse_active_players WHERE guild_id=? AND user_id=?", (guild_id, user_id)).fetchone() or db.execute("SELECT 1 FROM match_lineups l JOIN match_games g ON g.id=l.game_id WHERE g.guild_id=? AND g.mode='inhouse' AND g.status='playing' AND l.user_id=?", (guild_id, user_id)).fetchone():
                raise QueueError("You are already in an active inhouse")
            current = db.execute("SELECT queue_id,primary_lane,secondary_lane,fill FROM inhouse_entries WHERE guild_id=? AND user_id=?", (guild_id, user_id)).fetchone()
            if current and current["queue_id"] != queue_id:
                raise QueueError("You are already waiting in another queue")
            if preserve_preferences and current:
                secondary = current["secondary_lane"]
                if secondary == primary:
                    secondary = current["primary_lane"] if current["primary_lane"] != primary else None
                fill = bool(current["fill"])
            if secondary is not None and not queue["allow_secondary"]:
                raise QueueError("Secondary position is disabled for this queue")
            if fill and not queue["allow_fill"]:
                raise QueueError("Fill is disabled for this queue")
            rules = {row['scope']: row['role_id'] for row in db.execute("SELECT scope,role_id FROM inhouse_queue_roles WHERE guild_id=? AND queue_id=?", (guild_id, queue_id))}
            if rules:
                if member_role_ids is None:
                    raise QueueError("Discord roles are unavailable for this player")
                scopes = {'queue', *LANES} if fill else {'queue', primary, secondary}
                if any(role_id not in member_role_ids for scope, role_id in rules.items() if scope in scopes):
                    raise QueueError("You do not have the Discord roles required for these positions")
            if current:
                db.execute("UPDATE inhouse_entries SET primary_lane=?,secondary_lane=?,fill=? WHERE guild_id=? AND user_id=?", (primary, secondary, int(fill), guild_id, user_id))
            else:
                partner = db.execute("SELECT user_id FROM inhouse_entries WHERE guild_id=? AND queue_id=? AND duo_id=?", (guild_id, queue_id, user_id)).fetchone()
                db.execute("INSERT INTO inhouse_entries(queue_id,guild_id,user_id,primary_lane,secondary_lane,fill,joined_at,duo_id) VALUES(?,?,?,?,?,?,?,?)", (queue_id, guild_id, user_id, primary, secondary, int(fill), now, partner[0] if partner else None))

    def dissolve_duo(self, guild_id, queue_id, user_id):
        with self.transaction() as db:
            row = db.execute("SELECT duo_id FROM inhouse_entries WHERE guild_id=? AND queue_id=? AND user_id=?", (guild_id, queue_id, user_id)).fetchone()
            if not row or row[0] is None:
                raise QueueError("You do not have a duo in this queue")
            db.execute("UPDATE inhouse_entries SET duo_id=NULL WHERE guild_id=? AND queue_id=? AND (user_id=? OR (user_id=? AND duo_id=?))", (guild_id, queue_id, user_id, row[0], user_id))

    @staticmethod
    def _remove_waiting_entry(db, guild_id, queue_id, user_id):
        row = db.execute("SELECT duo_id FROM inhouse_entries WHERE guild_id=? AND queue_id=? AND user_id=?", (guild_id, queue_id, user_id)).fetchone()
        if not row:
            return False
        if row[0]:
            db.execute("UPDATE inhouse_entries SET duo_id=NULL WHERE guild_id=? AND queue_id=? AND user_id=? AND duo_id=?", (guild_id, queue_id, row[0], user_id))
        db.execute("DELETE FROM inhouse_entries WHERE guild_id=? AND queue_id=? AND user_id=?", (guild_id, queue_id, user_id))
        db.execute("UPDATE inhouse_duo_invites SET status='expired' WHERE guild_id=? AND queue_id=? AND status='pending' AND (inviter=? OR invitee=?)", (guild_id, queue_id, user_id, user_id))
        return True

    def leave(self, guild_id, queue_id, user_id):
        with self.transaction() as db:
            self._queue(db, guild_id, queue_id)
            if not self._remove_waiting_entry(db, guild_id, queue_id, user_id):
                raise QueueError("You are not waiting in this queue")

    def remove_player(self, guild_id, queue_id, user_id, actor_id):
        """Remove a queued player or cancel their ready check, with an audit event."""
        with self.transaction() as db:
            queue = self._queue(db, guild_id, queue_id)
            invites = [dict(row) for row in db.execute("SELECT * FROM inhouse_duo_invites WHERE guild_id=? AND queue_id=? AND status='pending' AND (inviter=? OR invitee=?)", (guild_id, queue_id, user_id, user_id))]
            reservation = db.execute("SELECT r.* FROM inhouse_reservations r JOIN inhouse_reservation_players p ON p.guild_id=r.guild_id AND p.reservation_id=r.id WHERE r.guild_id=? AND r.queue_id=? AND r.status='ready' AND p.user_id=?", (guild_id, queue_id, user_id)).fetchone()
            if reservation:
                db.execute("UPDATE inhouse_reservation_players SET confirmed=0 WHERE guild_id=? AND reservation_id=? AND user_id=?", (guild_id, reservation['id'], user_id))
                self._cancel_reservation(db, reservation)
                db.execute("UPDATE inhouse_duo_invites SET status='expired' WHERE guild_id=? AND queue_id=? AND status='pending' AND (inviter=? OR invitee=?)", (guild_id, queue_id, user_id, user_id))
            elif not self._remove_waiting_entry(db, guild_id, queue_id, user_id):
                raise QueueError("Player is not waiting or in a ready check for this queue")
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,subject_id,action,reason,created_at) VALUES(?,?,?,'queue_remove',?,?)", (guild_id, actor_id, user_id, json.dumps({"queue_id": queue_id, "reservation_id": reservation['id'] if reservation else None}), int(time.time())))
            return {"reservation": dict(reservation) if reservation else None, "invites": invites, "channel_id": queue['channel_id']}

    def invite(self, guild_id, queue_id, inviter, invitee, now=None):
        now = int(time.time()) if now is None else int(now)
        if inviter == invitee:
            raise QueueError("Choose another player")
        with self.transaction() as db:
            queue = self._queue(db, guild_id, queue_id)
            if not queue["enabled"]:
                raise QueueError("Queue is closed")
            if queue["suspended"]:
                raise QueueError("Queue is suspended")
            if not self._schedule_open(db, guild_id, queue_id, now):
                raise QueueError("Queue is outside its scheduled hours")
            if not queue["allow_duo"]:
                raise QueueError("Duos are disabled for this queue")
            rows = db.execute("SELECT user_id,duo_id FROM inhouse_entries WHERE guild_id=? AND queue_id=? AND user_id IN (?,?)", (guild_id, queue_id, inviter, invitee)).fetchall()
            if len(rows) != 2 or any(row["duo_id"] for row in rows):
                raise QueueError("Both players must be waiting without a duo")
            db.execute("UPDATE inhouse_duo_invites SET status='expired' WHERE guild_id=? AND queue_id=? AND status='pending' AND (inviter IN (?,?) OR invitee IN (?,?))", (guild_id, queue_id, inviter, invitee, inviter, invitee))
            return db.execute("INSERT INTO inhouse_duo_invites(guild_id,queue_id,inviter,invitee,status,created_at) VALUES(?,?,?,?,'pending',?)", (guild_id, queue_id, inviter, invitee, now)).lastrowid

    def respond_invite(self, guild_id, invite_id, actor, accept):
        with self.transaction() as db:
            invite = db.execute("SELECT * FROM inhouse_duo_invites WHERE guild_id=? AND id=? AND status='pending'", (guild_id, invite_id)).fetchone()
            if not invite or invite["invitee"] != actor:
                raise QueueError("Duo invitation is not available")
            if accept:
                queue = self._queue(db, guild_id, invite["queue_id"])
                if not queue["enabled"]:
                    raise QueueError("Queue is closed")
                if queue["suspended"]:
                    raise QueueError("Queue is suspended")
                if not self._schedule_open(db, guild_id, invite["queue_id"], time.time()):
                    raise QueueError("Queue is outside its scheduled hours")
                if not queue["allow_duo"]:
                    raise QueueError("Duos are disabled for this queue")
                rows = db.execute("SELECT user_id,duo_id FROM inhouse_entries WHERE guild_id=? AND queue_id=? AND user_id IN (?,?)", (guild_id, invite["queue_id"], invite["inviter"], actor)).fetchall()
                if len(rows) != 2 or any(row["duo_id"] for row in rows):
                    raise QueueError("Both players must be waiting without a duo")
                db.execute("UPDATE inhouse_entries SET duo_id=? WHERE guild_id=? AND queue_id=? AND user_id=? AND duo_id IS NULL", (actor, guild_id, invite["queue_id"], invite["inviter"]))
                db.execute("UPDATE inhouse_entries SET duo_id=? WHERE guild_id=? AND queue_id=? AND user_id=? AND duo_id IS NULL", (invite["inviter"], guild_id, invite["queue_id"], actor))
            db.execute("UPDATE inhouse_duo_invites SET status=? WHERE id=?", ("accepted" if accept else "declined", invite_id))

    def set_invite_notice(self, guild_id, invite_id, message_id):
        with self.transaction() as db:
            changed = db.execute("UPDATE inhouse_duo_invites SET notice_message_id=? WHERE guild_id=? AND id=? AND status='pending'", (message_id, guild_id, invite_id))
            if not changed.rowcount:
                raise QueueError("Duo invitation is not available")

    def invite_by_notice(self, guild_id, message_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM inhouse_duo_invites WHERE guild_id=? AND notice_message_id=?", (guild_id, message_id)).fetchone()
            return dict(row) if row else None

    def reserve(self, guild_id, queue_id, now=None):
        now = int(time.time()) if now is None else int(now)
        snapshot = self.get_queue(guild_id, queue_id)
        if not snapshot["enabled"]:
            raise QueueError("Queue is closed")
        if snapshot["suspended"]:
            raise QueueError("Queue is suspended")
        if not schedule_open(snapshot["schedule"], now):
            raise QueueError("Queue is outside its scheduled hours")
        entries = snapshot["entries"]
        teams = build_teams(entries)
        if not teams:
            return None
        rating_snapshot = None
        if self.ratings:
            selected = [player["user_id"] for player in teams]
            rating_snapshot = self.ratings.matchmaking_snapshot(guild_id, queue_id, selected)
            teams = balance_teams(teams, entries, rating_snapshot["ratings"])
        with self.transaction() as db:
            queue = self._queue(db, guild_id, queue_id)
            if not queue["enabled"]:
                raise QueueError("Queue is closed")
            if queue["suspended"]:
                raise QueueError("Queue is suspended")
            if not self._schedule_open(db, guild_id, queue_id, now):
                raise QueueError("Queue is outside its scheduled hours")
            self._release_finished(db, guild_id)
            current = [dict(row) for row in db.execute("SELECT * FROM inhouse_entries WHERE guild_id=? AND queue_id=? ORDER BY joined_at,user_id", (guild_id, queue_id))]
            if current != entries:
                raise QueueError("Queue changed during matchmaking; retry")
            if rating_snapshot is not None and rating_snapshot != self.ratings.matchmaking_snapshot_in_transaction(db, guild_id, queue_id, selected):
                raise QueueError("Ratings changed during matchmaking; retry")
            reservation_id = db.execute("INSERT INTO inhouse_reservations(guild_id,queue_id,status,expires_at,rating_scope_id,rating_rule_id,lobby_info) VALUES(?,?,'ready',?,?,?,?)", (guild_id, queue_id, now + queue["ready_seconds"], rating_snapshot["scope"] if rating_snapshot else None, rating_snapshot["rule_id"] if rating_snapshot else None, queue['lobby_info'])).lastrowid
            indexed = {row["user_id"]: row for row in entries}
            for player in teams:
                entry = indexed[player["user_id"]]
                if db.execute("SELECT 1 FROM inhouse_active_players WHERE guild_id=? AND user_id=?", (guild_id, player["user_id"])).fetchone() or db.execute("SELECT 1 FROM match_lineups l JOIN match_games g ON g.id=l.game_id WHERE g.guild_id=? AND g.mode='inhouse' AND g.status='playing' AND l.user_id=?", (guild_id, player["user_id"])).fetchone():
                    raise QueueError("A player is already in an active inhouse")
                db.execute("INSERT INTO inhouse_reservation_players(reservation_id,guild_id,user_id,side,lane,primary_lane,secondary_lane,fill,joined_at,duo_id) VALUES(?,?,?,?,?,?,?,?,?,?)", (reservation_id,guild_id,player["user_id"],player["side"],player["lane"],entry["primary_lane"],entry["secondary_lane"],entry["fill"],entry["joined_at"],entry["duo_id"]))
                db.execute("INSERT INTO inhouse_active_players VALUES(?,?,?)", (guild_id, player["user_id"], reservation_id))
                db.execute("DELETE FROM inhouse_entries WHERE guild_id=? AND user_id=?", (guild_id, player["user_id"]))
            return reservation_id

    def get_reservation(self, guild_id, reservation_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM inhouse_reservations WHERE guild_id=? AND id=?", (guild_id, reservation_id)).fetchone()
            if not row:
                raise QueueError("Ready check not found")
            data = dict(row)
            data["players"] = [dict(x) for x in db.execute("SELECT * FROM inhouse_reservation_players WHERE guild_id=? AND reservation_id=? ORDER BY side,lane", (guild_id, reservation_id))]
            return data

    @staticmethod
    def _cancel_reservation(db, reservation):
        players = db.execute("SELECT * FROM inhouse_reservation_players WHERE reservation_id=? AND guild_id=?", (reservation["id"], reservation["guild_id"])).fetchall()
        confirmed = {p["user_id"] for p in players if p["confirmed"] and p["user_id"] is not None}
        for p in players:
            if p["user_id"] in confirmed:
                # Retain the absent partner: this player waits for them unless
                # they explicitly dissolve the duo.
                duo_id = p["duo_id"]
                db.execute("INSERT INTO inhouse_entries(queue_id,guild_id,user_id,primary_lane,secondary_lane,fill,joined_at,duo_id) VALUES(?,?,?,?,?,?,?,?)", (reservation["queue_id"], reservation["guild_id"], p["user_id"], p["primary_lane"], p["secondary_lane"], p["fill"], p["joined_at"], duo_id))
        db.execute("DELETE FROM inhouse_active_players WHERE guild_id=? AND reservation_id=?", (reservation["guild_id"], reservation["id"]))
        db.execute("UPDATE inhouse_reservations SET status='cancelled' WHERE id=? AND guild_id=?", (reservation["id"], reservation["guild_id"]))

    def ready(self, guild_id, reservation_id, user_id, accept, now=None):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            reservation = db.execute("SELECT * FROM inhouse_reservations WHERE guild_id=? AND id=?", (guild_id, reservation_id)).fetchone()
            if not reservation:
                raise QueueError("Ready check not found")
            player = db.execute("SELECT * FROM inhouse_reservation_players WHERE guild_id=? AND reservation_id=? AND user_id=?", (guild_id, reservation_id, user_id)).fetchone()
            if not player:
                raise QueueError("You are not in this ready check")
            if reservation["status"] == "started":
                return {"status": "started", "match_id": reservation["match_id"]}
            if reservation["status"] != "ready":
                raise QueueError("Ready check is no longer active")
            if not accept or reservation["expires_at"] <= now:
                if not accept:
                    db.execute("UPDATE inhouse_reservation_players SET confirmed=0 WHERE guild_id=? AND reservation_id=? AND user_id=?", (guild_id, reservation_id, user_id))
                self._cancel_reservation(db, reservation)
                return {"status": "cancelled", "match_id": None}
            db.execute("UPDATE inhouse_reservation_players SET confirmed=1 WHERE guild_id=? AND reservation_id=? AND user_id=?", (guild_id, reservation_id, user_id))
            remaining = db.execute("SELECT COUNT(*) FROM inhouse_reservation_players WHERE guild_id=? AND reservation_id=? AND (confirmed=0 OR user_id IS NULL)", (guild_id, reservation_id)).fetchone()[0]
            if remaining:
                return {"status": "ready", "match_id": None}
            if self.match_create is None:
                raise QueueError("Match creation is unavailable")
            players = db.execute("SELECT user_id,side,lane FROM inhouse_reservation_players WHERE guild_id=? AND reservation_id=?", (guild_id, reservation_id)).fetchall()
            lineup = [dict(p) for p in players]
            queue = self._queue(db, guild_id, reservation["queue_id"])
            match_id = self.match_create(db, guild_id, lineup, now, f"inhouse-reservation:{guild_id}:{reservation_id}", bool(queue["test_mode"]), reservation_id)
            if self.ratings:
                self.ratings.snapshot(db, guild_id, reservation["queue_id"], match_id, lineup, bool(queue["test_mode"]), reservation["rating_scope_id"], reservation["rating_rule_id"])
            if self.seasons:
                self.seasons.snapshot_in_transaction(db, guild_id, match_id)
            if self.voice:
                db.execute("SAVEPOINT voice_snapshot")
                try:
                    self.voice.prepare_in_transaction(db, guild_id, match_id)
                    db.execute("RELEASE voice_snapshot")
                except (sqlite3.Error, ValueError) as exc:
                    db.execute("ROLLBACK TO voice_snapshot")
                    db.execute("RELEASE voice_snapshot")
                    log.warning("Could not capture voice configuration for match %s (%s)", match_id, type(exc).__name__)
            db.execute("UPDATE inhouse_reservations SET status='started',match_id=? WHERE guild_id=? AND id=?", (match_id, guild_id, reservation_id))
            return {"status": "started", "match_id": match_id}

    def set_notice(self, guild_id, reservation_id, channel_id, message_id):
        with self.transaction() as db:
            changed = db.execute("UPDATE inhouse_reservations SET notice_channel_id=?,notice_message_id=? WHERE guild_id=? AND id=? AND status='ready' AND notice_message_id IS NULL", (channel_id, message_id, guild_id, reservation_id))
            if not changed.rowcount:
                raise QueueError("Ready check is no longer active")

    def reservation_by_notice(self, guild_id, message_id):
        with self.transaction() as db:
            row = db.execute("SELECT id FROM inhouse_reservations WHERE guild_id=? AND notice_message_id=?", (guild_id, message_id)).fetchone()
            return row[0] if row else None

    def clear_missing_notice(self, guild_id, reservation_id, message_id):
        with self.transaction() as db:
            db.execute("UPDATE inhouse_reservations SET notice_channel_id=NULL,notice_message_id=NULL WHERE guild_id=? AND id=? AND status='ready' AND notice_message_id=?", (guild_id, reservation_id, message_id))

    def expire(self, now=None):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            rows = db.execute("SELECT * FROM inhouse_reservations WHERE status='ready' AND expires_at<=?", (now,)).fetchall()
            expired = [dict(row) for row in rows]
            for row in rows:
                self._cancel_reservation(db, row)
            return expired

    def pending(self):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT * FROM inhouse_reservations WHERE status='ready' ORDER BY id")]

    def pending_for_guild(self, guild_id):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT id,queue_id,status,expires_at FROM inhouse_reservations WHERE guild_id=? AND status='ready' ORDER BY id", (guild_id,))]

    def set_lobby(self, guild_id, reservation_id, thread_id):
        with self.transaction() as db:
            changed = db.execute("UPDATE inhouse_reservations SET lobby_thread_id=? WHERE guild_id=? AND id=? AND status='started' AND lobby_thread_id IS NULL", (thread_id, guild_id, reservation_id))
            if not changed.rowcount:
                raise QueueError("Lobby is already linked or unavailable")

    def set_lobby_message(self, guild_id, reservation_id, thread_id, message_id):
        with self.transaction() as db:
            changed = db.execute("UPDATE inhouse_reservations SET lobby_message_id=? WHERE guild_id=? AND id=? AND lobby_thread_id=? AND lobby_message_id IS NULL", (message_id, guild_id, reservation_id, thread_id))
            if not changed.rowcount:
                raise QueueError("Lobby message is already linked or unavailable")

    def clear_missing_lobby(self, guild_id, reservation_id, thread_id):
        with self.transaction() as db:
            db.execute("UPDATE inhouse_reservations SET lobby_thread_id=NULL,lobby_message_id=NULL WHERE guild_id=? AND id=? AND lobby_thread_id=?", (guild_id, reservation_id, thread_id))

    def clear_missing_lobby_message(self, guild_id, reservation_id, message_id):
        with self.transaction() as db:
            db.execute("UPDATE inhouse_reservations SET lobby_message_id=NULL WHERE guild_id=? AND id=? AND lobby_message_id=?", (guild_id, reservation_id, message_id))

    def reservation_by_thread(self, guild_id, thread_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM inhouse_reservations WHERE guild_id=? AND lobby_thread_id=?", (guild_id, thread_id)).fetchone()
            return dict(row) if row else None

    def reservation_by_match(self, guild_id, game_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM inhouse_reservations WHERE guild_id=? AND match_id=?", (guild_id, game_id)).fetchone()
            return dict(row) if row else None

    def user_references(self, user_id):
        with self.transaction() as db:
            waiting = [dict(row) for row in db.execute("SELECT guild_id,queue_id FROM inhouse_entries WHERE user_id=? OR duo_id=?", (user_id, user_id))]
            reservations = [dict(row) for row in db.execute("SELECT DISTINCT r.* FROM inhouse_reservations r JOIN inhouse_reservation_players p ON p.guild_id=r.guild_id AND p.reservation_id=r.id WHERE p.user_id=?", (user_id,))]
            return {"queues": waiting, "reservations": reservations}

    def delete_user(self, user_id):
        with self.transaction() as db:
            for reservation in db.execute("SELECT r.* FROM inhouse_reservations r JOIN inhouse_reservation_players p ON p.reservation_id=r.id AND p.guild_id=r.guild_id WHERE r.status='ready' AND p.user_id=?", (user_id,)).fetchall():
                db.execute("UPDATE inhouse_reservation_players SET confirmed=0 WHERE reservation_id=? AND user_id=?", (reservation["id"], user_id))
                self._cancel_reservation(db, reservation)
            db.execute("UPDATE inhouse_entries SET duo_id=NULL WHERE duo_id=?", (user_id,))
            db.execute("DELETE FROM inhouse_entries WHERE user_id=?", (user_id,))
            db.execute("DELETE FROM inhouse_active_players WHERE user_id=?", (user_id,))
            db.execute("UPDATE inhouse_reservation_players SET user_id=NULL,duo_id=NULL WHERE user_id=?", (user_id,))
            db.execute("UPDATE inhouse_reservation_players SET duo_id=NULL WHERE duo_id=?", (user_id,))
            db.execute("DELETE FROM inhouse_duo_invites WHERE inviter=? OR invitee=?", (user_id, user_id))
