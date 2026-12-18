"""Versioned SQLite schema for Inhouse matches and result events."""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


class MatchSchema:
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
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS match_schema(version INTEGER NOT NULL)")
            rows = db.execute("SELECT version FROM match_schema").fetchall()
            if rows:
                if len(rows) != 1 or rows[0][0] != 1:
                    raise RuntimeError("Unsupported match schema version")
                return
            for sql in (
                "CREATE TABLE match_games (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, encounter_id INTEGER CHECK(encounter_id IS NULL), number INTEGER NOT NULL, status TEXT NOT NULL CHECK(status IN ('preparing','playing','finished','void')), blue_side TEXT NOT NULL CHECK(blue_side IN ('a','b')), winner TEXT CHECK(winner IN ('a','b')), result_actor INTEGER, result_at INTEGER, void_reason TEXT, created_at INTEGER NOT NULL, confirmed_a INTEGER NOT NULL DEFAULT 0, confirmed_b INTEGER NOT NULL DEFAULT 0, mode TEXT NOT NULL DEFAULT 'inhouse' CHECK(mode='inhouse'), result_state TEXT NOT NULL DEFAULT 'none' CHECK(result_state IN ('none','pending','disputed','confirmed','void')), proposed_winner TEXT, proposed_by INTEGER, proposed_side TEXT, is_test INTEGER NOT NULL DEFAULT 0 CHECK(is_test IN (0,1)), duration_seconds INTEGER CHECK(duration_seconds IS NULL OR duration_seconds BETWEEN 60 AND 21600), UNIQUE(encounter_id,number), UNIQUE(guild_id,id))",
                "CREATE TABLE match_lineups (game_id INTEGER NOT NULL, side TEXT NOT NULL CHECK(side IN ('a','b')), lane TEXT NOT NULL CHECK(lane IN ('top','jungle','mid','adc','support')), user_id INTEGER, PRIMARY KEY(game_id,side,lane), UNIQUE(game_id,user_id), FOREIGN KEY(game_id) REFERENCES match_games(id) ON DELETE CASCADE)",
                "CREATE TABLE match_photos (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, game_id INTEGER NOT NULL, actor_id INTEGER, channel_id INTEGER NOT NULL, message_id INTEGER NOT NULL, url TEXT NOT NULL, created_at INTEGER NOT NULL, FOREIGN KEY(guild_id,game_id) REFERENCES match_games(guild_id,id))",
                "CREATE TABLE match_results (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, game_id INTEGER NOT NULL, actor_id INTEGER, old_winner TEXT, new_winner TEXT NOT NULL, reason TEXT NOT NULL, created_at INTEGER NOT NULL, action TEXT NOT NULL DEFAULT 'legacy_result', request_key TEXT, related_report_id INTEGER, FOREIGN KEY(guild_id,game_id) REFERENCES match_games(guild_id,id))",
                "CREATE TABLE match_stats (game_id INTEGER NOT NULL, side TEXT NOT NULL, lane TEXT NOT NULL, stats TEXT NOT NULL, PRIMARY KEY(game_id,side,lane), FOREIGN KEY(game_id,side,lane) REFERENCES match_lineups(game_id,side,lane))",
                "CREATE TABLE match_admin_actions (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, game_id INTEGER NOT NULL, actor_id INTEGER, action TEXT NOT NULL, details TEXT NOT NULL, created_at INTEGER NOT NULL, FOREIGN KEY(guild_id,game_id) REFERENCES match_games(guild_id,id))",
                "CREATE TABLE match_create_requests (guild_id INTEGER NOT NULL, request_key TEXT NOT NULL, game_id INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(guild_id,request_key), FOREIGN KEY(guild_id,game_id) REFERENCES match_games(guild_id,id))",
                "CREATE TABLE match_request_aliases (guild_id INTEGER NOT NULL, request_key TEXT NOT NULL, event_id INTEGER NOT NULL REFERENCES match_results(id), PRIMARY KEY(guild_id,request_key))",
                "CREATE UNIQUE INDEX match_result_request ON match_results(guild_id,request_key) WHERE request_key IS NOT NULL",
            ):
                db.execute(sql)
            db.execute("INSERT INTO match_schema VALUES(1)")

    def delete_user(self, user_id):
        with self.transaction() as db:
            db.execute("UPDATE match_lineups SET user_id=NULL WHERE user_id=?", (user_id,))
            db.execute("UPDATE match_games SET result_actor=NULL WHERE result_actor=?", (user_id,))
            db.execute("UPDATE match_games SET proposed_by=NULL WHERE proposed_by=?", (user_id,))
            db.execute("UPDATE match_results SET actor_id=NULL WHERE actor_id=?", (user_id,))
            db.execute("UPDATE match_photos SET actor_id=NULL WHERE actor_id=?", (user_id,))
            db.execute("UPDATE match_admin_actions SET actor_id=NULL WHERE actor_id=?", (user_id,))
            for row in db.execute("SELECT guild_id,request_key,payload FROM match_create_requests").fetchall():
                if any(player[2] == user_id for player in json.loads(row["payload"])):
                    db.execute("UPDATE match_create_requests SET payload='[]' WHERE guild_id=? AND request_key=?", (row["guild_id"], row["request_key"]))
