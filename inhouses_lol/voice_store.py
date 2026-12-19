"""Durable voice-channel ownership for optional Inhouse team rooms."""

import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


class VoiceError(ValueError):
    pass


class VoiceStore:
    def __init__(self, path):
        self.path = Path(path)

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
        with self.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS voice_schema(version INTEGER NOT NULL)")
            row = db.execute("SELECT version FROM voice_schema").fetchone()
            if row:
                if row[0] != 1:
                    raise VoiceError("Unsupported voice schema")
                return
            db.execute("CREATE TABLE inhouse_voice_config(guild_id INTEGER PRIMARY KEY,enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),category_id INTEGER,waiting_id INTEGER)")
            db.execute("CREATE TABLE inhouse_voice_sessions(guild_id INTEGER NOT NULL,game_id INTEGER NOT NULL,category_id INTEGER NOT NULL,waiting_id INTEGER,movement_claimed INTEGER NOT NULL DEFAULT 0 CHECK(movement_claimed IN (0,1)),lobby_synced INTEGER NOT NULL DEFAULT 0 CHECK(lobby_synced IN (0,1)),PRIMARY KEY(guild_id,game_id),FOREIGN KEY(guild_id,game_id) REFERENCES match_games(guild_id,id))")
            db.execute("CREATE TABLE inhouse_voice_rooms(guild_id INTEGER NOT NULL,game_id INTEGER NOT NULL,side TEXT NOT NULL CHECK(side IN ('a','b')),name TEXT NOT NULL,channel_id INTEGER,state TEXT NOT NULL CHECK(state IN ('creating','active','uncertain','deleted')),PRIMARY KEY(guild_id,game_id,side),FOREIGN KEY(guild_id,game_id) REFERENCES inhouse_voice_sessions(guild_id,game_id))")
            db.execute("CREATE UNIQUE INDEX inhouse_voice_channel_unique ON inhouse_voice_rooms(channel_id) WHERE channel_id IS NOT NULL")
            db.execute("INSERT INTO voice_schema VALUES(1)")

    def configure(self, guild_id, enabled, category_id, waiting_id, actor_id):
        if enabled and (not isinstance(category_id, int) or isinstance(category_id, bool) or category_id <= 0):
            raise VoiceError("A valid voice category is required")
        if waiting_id is not None and (not isinstance(waiting_id, int) or isinstance(waiting_id, bool) or waiting_id <= 0):
            raise VoiceError("Invalid waiting voice channel")
        with self.transaction() as db:
            db.execute("INSERT INTO inhouse_voice_config VALUES(?,?,?,?) ON CONFLICT(guild_id) DO UPDATE SET enabled=excluded.enabled,category_id=excluded.category_id,waiting_id=excluded.waiting_id", (guild_id, int(bool(enabled)), category_id, waiting_id))
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'inhouse_voice_config',?,?)", (guild_id, actor_id, json.dumps({"enabled": bool(enabled), "category_id": category_id, "waiting_id": waiting_id}), int(time.time())))

    def config(self, guild_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM inhouse_voice_config WHERE guild_id=?", (guild_id,)).fetchone()
            return dict(row) if row else None

    def session(self, guild_id, game_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM inhouse_voice_sessions WHERE guild_id=? AND game_id=?", (guild_id, game_id)).fetchone()
            if not row:
                return None
            result = dict(row)
            result["rooms"] = [dict(room) for room in db.execute("SELECT * FROM inhouse_voice_rooms WHERE guild_id=? AND game_id=? ORDER BY side", (guild_id, game_id))]
            return result

    @staticmethod
    def prepare_in_transaction(db, guild_id, game_id):
        current = db.execute("SELECT * FROM inhouse_voice_sessions WHERE guild_id=? AND game_id=?", (guild_id, game_id)).fetchone()
        if current:
            return dict(current)
        row = db.execute("SELECT c.category_id,c.waiting_id FROM inhouse_voice_config c JOIN match_games g ON g.guild_id=c.guild_id WHERE c.guild_id=? AND c.enabled=1 AND g.id=? AND g.mode='inhouse' AND g.status='playing' AND g.is_test=0", (guild_id, game_id)).fetchone()
        if not row or not row["category_id"]:
            return None
        db.execute("INSERT INTO inhouse_voice_sessions(guild_id,game_id,category_id,waiting_id) VALUES(?,?,?,?)", (guild_id, game_id, row["category_id"], row["waiting_id"]))
        return {"guild_id": guild_id, "game_id": game_id, "category_id": row["category_id"], "waiting_id": row["waiting_id"], "movement_claimed": 0, "lobby_synced": 0}

    def claim_movement(self, guild_id, game_id):
        with self.transaction() as db:
            return bool(db.execute("UPDATE inhouse_voice_sessions SET movement_claimed=1 WHERE guild_id=? AND game_id=? AND movement_claimed=0 AND EXISTS(SELECT 1 FROM match_games g WHERE g.guild_id=? AND g.id=? AND g.status='playing') AND (SELECT COUNT(*) FROM inhouse_voice_rooms r WHERE r.guild_id=? AND r.game_id=? AND r.state='active')=2", (guild_id, game_id, guild_id, game_id, guild_id, game_id)).rowcount)

    def mark_lobby_synced(self, guild_id, game_id):
        with self.transaction() as db:
            db.execute("UPDATE inhouse_voice_sessions SET lobby_synced=1 WHERE guild_id=? AND game_id=?", (guild_id, game_id))

    def claim(self, guild_id, game_id, side):
        if side not in ('a', 'b'):
            raise VoiceError("Invalid team")
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM inhouse_voice_rooms WHERE guild_id=? AND game_id=? AND side=?", (guild_id, game_id, side)).fetchone():
                return None
            active = db.execute("SELECT 1 FROM inhouse_voice_sessions s JOIN match_games g ON g.guild_id=s.guild_id AND g.id=s.game_id JOIN inhouse_voice_config c ON c.guild_id=s.guild_id WHERE s.guild_id=? AND s.game_id=? AND g.status='playing' AND c.enabled=1 AND c.category_id=s.category_id", (guild_id, game_id)).fetchone()
            if not active:
                return None
            name = f"inhouse-{game_id}-{side}-{secrets.token_hex(4)}"
            db.execute("INSERT INTO inhouse_voice_rooms(guild_id,game_id,side,name,state) VALUES(?,?,?,?,'creating')", (guild_id, game_id, side, name))
            return name

    def complete(self, guild_id, game_id, side, name, channel_id):
        with self.transaction() as db:
            existing = db.execute("SELECT state,channel_id FROM inhouse_voice_rooms WHERE guild_id=? AND game_id=? AND side=? AND name=?", (guild_id, game_id, side, name)).fetchone()
            if existing and existing["state"] == "active" and existing["channel_id"] == channel_id:
                return
            result = db.execute("UPDATE inhouse_voice_rooms SET state='active',channel_id=? WHERE guild_id=? AND game_id=? AND side=? AND name=? AND state='creating'", (channel_id, guild_id, game_id, side, name))
            if not result.rowcount:
                raise VoiceError("Voice creation is no longer pending")

    def uncertain(self, guild_id, game_id, side, name):
        with self.transaction() as db:
            db.execute("UPDATE inhouse_voice_rooms SET state='uncertain' WHERE guild_id=? AND game_id=? AND side=? AND name=? AND state='creating'", (guild_id, game_id, side, name))

    def bind_verified(self, guild_id, game_id, side, name, channel_id, actor_id):
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM inhouse_voice_rooms WHERE guild_id=? AND channel_id=? AND NOT (game_id=? AND side=?)", (guild_id, channel_id, game_id, side)).fetchone():
                raise VoiceError("Voice channel is already assigned")
            result = db.execute("UPDATE inhouse_voice_rooms SET state='active',channel_id=? WHERE guild_id=? AND game_id=? AND side=? AND name=? AND state IN ('creating','uncertain')", (channel_id, guild_id, game_id, side, name))
            if not result.rowcount:
                raise VoiceError("Voice room is no longer awaiting verification")
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'inhouse_voice_bind',?,?)", (guild_id, actor_id, json.dumps({"game_id": game_id, "side": side, "channel_id": channel_id}), int(time.time())))

    def mark_deleted(self, guild_id, game_id, side, channel_id):
        with self.transaction() as db:
            db.execute("UPDATE inhouse_voice_rooms SET state='deleted' WHERE guild_id=? AND game_id=? AND side=? AND channel_id=? AND state='active'", (guild_id, game_id, side, channel_id))

    def work_items(self, guild_id):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT s.game_id,g.status FROM inhouse_voice_sessions s JOIN match_games g ON g.guild_id=s.guild_id AND g.id=s.game_id WHERE s.guild_id=? AND (g.status='playing' OR EXISTS(SELECT 1 FROM inhouse_voice_rooms r WHERE r.guild_id=s.guild_id AND r.game_id=s.game_id AND r.state='active')) ORDER BY s.game_id", (guild_id,))]

    def issues(self, guild_id):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT game_id,side,name,state FROM inhouse_voice_rooms WHERE guild_id=? AND state IN ('creating','uncertain') ORDER BY game_id,side", (guild_id,))]

    def user_rooms(self, user_id):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT DISTINCT r.guild_id,r.game_id,r.channel_id,r.state FROM inhouse_voice_rooms r JOIN match_lineups l ON l.game_id=r.game_id AND l.side=r.side WHERE r.state IN ('creating','uncertain','active') AND l.user_id=?", (user_id,))]
