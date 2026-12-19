"""Optional Inhouse seasons; existing competitive ratings remain authoritative."""

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


class SeasonError(ValueError):
    pass


class SeasonStore:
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
            db.execute("CREATE TABLE IF NOT EXISTS season_schema(version INTEGER NOT NULL)")
            row = db.execute("SELECT version FROM season_schema").fetchone()
            if row:
                if row[0] != 1:
                    raise SeasonError("Unsupported season schema")
                return
            db.execute("CREATE TABLE inhouse_seasons(id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,name TEXT NOT NULL,status TEXT NOT NULL CHECK(status IN ('active','closed')),started_at INTEGER NOT NULL,ended_at INTEGER,UNIQUE(guild_id,id))")
            db.execute("CREATE UNIQUE INDEX one_active_inhouse_season ON inhouse_seasons(guild_id) WHERE status='active'")
            db.execute("CREATE TABLE inhouse_season_games(guild_id INTEGER NOT NULL,season_id INTEGER NOT NULL,game_id INTEGER NOT NULL,PRIMARY KEY(guild_id,game_id),FOREIGN KEY(guild_id,season_id) REFERENCES inhouse_seasons(guild_id,id),FOREIGN KEY(guild_id,game_id) REFERENCES match_games(guild_id,id))")
            db.execute("INSERT INTO season_schema VALUES(1)")

    def start(self, guild_id, name, actor_id, now=None):
        name = name.strip()
        if not name or len(name) > 80:
            raise SeasonError("Invalid season name")
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM inhouse_seasons WHERE guild_id=? AND status='active'", (guild_id,)).fetchone():
                raise SeasonError("A season is already active")
            season_id = db.execute("INSERT INTO inhouse_seasons(guild_id,name,status,started_at) VALUES(?,?,'active',?)", (guild_id, name, now)).lastrowid
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'inhouse_season_start',?,?)", (guild_id, actor_id, json.dumps({"season_id": season_id}), now))
            return season_id

    def close(self, guild_id, actor_id, now=None, expected_id=None):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            row = db.execute("SELECT id,started_at FROM inhouse_seasons WHERE guild_id=? AND status='active'", (guild_id,)).fetchone()
            if row is None:
                raise SeasonError("There is no active season")
            if expected_id is not None and row["id"] != expected_id:
                raise SeasonError("This season confirmation is outdated")
            if now < row["started_at"]:
                raise SeasonError("Season end precedes its start")
            db.execute("UPDATE inhouse_seasons SET status='closed',ended_at=? WHERE guild_id=? AND id=?", (now, guild_id, row["id"]))
            db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'inhouse_season_close',?,?)", (guild_id, actor_id, json.dumps({"season_id": row["id"]}), now))
            return row["id"]

    @staticmethod
    def snapshot_in_transaction(db, guild_id, game_id):
        row = db.execute("SELECT id FROM inhouse_seasons WHERE guild_id=? AND status='active'", (guild_id,)).fetchone()
        if row:
            db.execute("INSERT OR IGNORE INTO inhouse_season_games(guild_id,season_id,game_id) SELECT ?,?,id FROM match_games WHERE guild_id=? AND id=? AND mode='inhouse' AND is_test=0", (guild_id, row["id"], guild_id, game_id))

    def list(self, guild_id):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT * FROM inhouse_seasons WHERE guild_id=? ORDER BY id DESC", (guild_id,))]

    def get(self, guild_id, season_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM inhouse_seasons WHERE guild_id=? AND id=?", (guild_id, season_id)).fetchone()
            if not row:
                raise SeasonError("Season not found")
            return dict(row)

    def leaderboard(self, guild_id, season_id, scope_id=0, limit=10, offset=0):
        with self.transaction() as db:
            if not db.execute("SELECT 1 FROM inhouse_seasons WHERE guild_id=? AND id=?", (guild_id, season_id)).fetchone():
                raise SeasonError("Season not found")
            sql = """WITH eligible AS (
                SELECT m.token,m.after,m.side,g.winner,g.created_at,g.id,
                       ROW_NUMBER() OVER (PARTITION BY m.token ORDER BY g.created_at DESC,g.id DESC) AS position
                FROM inhouse_season_games sg
                JOIN match_games g ON g.guild_id=sg.guild_id AND g.id=sg.game_id
                JOIN rating_movements m ON m.guild_id=g.guild_id AND m.game_id=g.id AND m.scope_id=?
                WHERE sg.guild_id=? AND sg.season_id=? AND g.status='finished' AND g.result_state='confirmed' AND g.is_test=0
            ) SELECT p.user_id,MAX(CASE WHEN e.position=1 THEN e.after END) AS rating,
                     COUNT(*) AS games,SUM(CASE WHEN e.side=e.winner THEN 1 ELSE 0 END) AS wins,
                     SUM(CASE WHEN e.side!=e.winner THEN 1 ELSE 0 END) AS losses
              FROM eligible e JOIN rating_players p ON p.guild_id=? AND p.token=e.token
              WHERE p.user_id IS NOT NULL GROUP BY e.token,p.user_id
              ORDER BY rating DESC,p.user_id LIMIT ? OFFSET ?"""
            return [dict(row) for row in db.execute(sql, (scope_id, guild_id, season_id, guild_id, max(1, min(int(limit), 25)), max(0, int(offset))))]
