"""Transactional storage for independent training games.

Legacy Red Config records are intentionally never imported or modified here.
"""

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


LANES = ("top", "jungle", "mid", "adc", "support")
SCHEMA_VERSION = 6


class TrainingError(ValueError):
    pass


class TrainingStore:
    def __init__(self, path, moderation=None):
        self.path = Path(path)
        self.moderation = moderation

    @contextmanager
    def transaction(self, enforce_foreign_keys=True):
        db = sqlite3.connect(str(self.path), timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=" + ("ON" if enforce_foreign_keys else "OFF"))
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
        with self.transaction(enforce_foreign_keys=False) as db:
            db.execute("CREATE TABLE IF NOT EXISTS training_schema (version INTEGER NOT NULL)")
            row = db.execute("SELECT version FROM training_schema").fetchone()
            version = row[0] if row else 0
            if version > SCHEMA_VERSION:
                raise TrainingError("Training database schema is newer than this cog")
            if version == 0:
                statements = (
                    "CREATE TABLE training_posts (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, author_id INTEGER, channel_id INTEGER NOT NULL, message_id INTEGER, start_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, details TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('open','matched','expired','cancelled')), UNIQUE(guild_id,id))",
                    "CREATE TABLE training_post_signups (post_id INTEGER NOT NULL, side TEXT NOT NULL CHECK(side IN ('a','b')), lane TEXT NOT NULL CHECK(lane IN ('top','jungle','mid','adc','support')), user_id INTEGER, PRIMARY KEY(post_id,side,lane), UNIQUE(post_id,user_id), FOREIGN KEY(post_id) REFERENCES training_posts(id))",
                    "CREATE TABLE training_encounters (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, post_id INTEGER NOT NULL UNIQUE, captain_a INTEGER, captain_b INTEGER, thread_id INTEGER, status TEXT NOT NULL CHECK(status IN ('active','closed')), last_activity INTEGER NOT NULL, FOREIGN KEY(guild_id,post_id) REFERENCES training_posts(guild_id,id), UNIQUE(guild_id,id))",
                    "CREATE TABLE training_games (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, encounter_id INTEGER NOT NULL, number INTEGER NOT NULL, status TEXT NOT NULL CHECK(status IN ('preparing','playing','finished','void')), blue_side TEXT NOT NULL CHECK(blue_side IN ('a','b')), winner TEXT CHECK(winner IN ('a','b')), result_actor INTEGER, result_at INTEGER, void_reason TEXT, created_at INTEGER NOT NULL, FOREIGN KEY(guild_id,encounter_id) REFERENCES training_encounters(guild_id,id), UNIQUE(encounter_id,number), UNIQUE(guild_id,id))",
                    "CREATE UNIQUE INDEX one_active_training_game ON training_games(encounter_id) WHERE status IN ('preparing','playing')",
                    "CREATE TABLE training_lineups (game_id INTEGER NOT NULL, side TEXT NOT NULL CHECK(side IN ('a','b')), lane TEXT NOT NULL CHECK(lane IN ('top','jungle','mid','adc','support')), user_id INTEGER, PRIMARY KEY(game_id,side,lane), UNIQUE(game_id,user_id), FOREIGN KEY(game_id) REFERENCES training_games(id) ON DELETE CASCADE)",
                    "CREATE TABLE training_proposals (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, encounter_id INTEGER NOT NULL, accepted_a INTEGER NOT NULL DEFAULT 0, accepted_b INTEGER NOT NULL DEFAULT 0, expires_at INTEGER NOT NULL, status TEXT NOT NULL CHECK(status IN ('pending','accepted','consumed','declined','expired')), FOREIGN KEY(guild_id,encounter_id) REFERENCES training_encounters(guild_id,id))",
                    "CREATE UNIQUE INDEX one_pending_training_proposal ON training_proposals(encounter_id) WHERE status='pending'",
                    "CREATE TABLE training_photos (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, game_id INTEGER NOT NULL, actor_id INTEGER, channel_id INTEGER NOT NULL, message_id INTEGER NOT NULL, url TEXT NOT NULL, created_at INTEGER NOT NULL, FOREIGN KEY(guild_id,game_id) REFERENCES training_games(guild_id,id))",
                    "CREATE TABLE training_results (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, game_id INTEGER NOT NULL, actor_id INTEGER, old_winner TEXT, new_winner TEXT NOT NULL, reason TEXT NOT NULL, created_at INTEGER NOT NULL, FOREIGN KEY(guild_id,game_id) REFERENCES training_games(guild_id,id))",
                    "CREATE TABLE training_stats (game_id INTEGER NOT NULL, side TEXT NOT NULL, lane TEXT NOT NULL, stats TEXT NOT NULL, PRIMARY KEY(game_id,side,lane), FOREIGN KEY(game_id,side,lane) REFERENCES training_lineups(game_id,side,lane))",
                )
                for sql in statements:
                    db.execute(sql)
                db.execute("INSERT INTO training_schema(version) VALUES (1)")
                version = 1
            if version == 1:
                db.execute("ALTER TABLE training_proposals ADD COLUMN previous_game_id INTEGER REFERENCES training_games(id)")
                db.execute("ALTER TABLE training_games ADD COLUMN confirmed_a INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE training_games ADD COLUMN confirmed_b INTEGER NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE training_encounters ADD COLUMN team_a_id INTEGER")
                db.execute("ALTER TABLE training_encounters ADD COLUMN team_b_id INTEGER")
                db.execute("ALTER TABLE training_encounters ADD COLUMN team_a_name TEXT")
                db.execute("ALTER TABLE training_encounters ADD COLUMN team_b_name TEXT")
                for encounter in db.execute("SELECT e.id,p.details FROM training_encounters e JOIN training_posts p ON p.id=e.post_id").fetchall():
                    details = json.loads(encounter["details"])
                    db.execute("UPDATE training_encounters SET team_a_id=?,team_a_name=? WHERE id=?", (details.get("team_id"), details.get("team_name"), encounter["id"]))
                db.execute("CREATE TABLE training_controls (guild_id INTEGER NOT NULL, message_id INTEGER NOT NULL, encounter_id INTEGER NOT NULL, game_id INTEGER, proposal_id INTEGER, PRIMARY KEY(guild_id,message_id), FOREIGN KEY(guild_id,encounter_id) REFERENCES training_encounters(guild_id,id))")
                db.execute("UPDATE training_proposals SET status='expired' WHERE status IN ('pending','accepted')")
                db.execute("CREATE UNIQUE INDEX one_live_proposal_per_game ON training_proposals(previous_game_id) WHERE status IN ('pending','accepted','consumed')")
                db.execute("UPDATE training_schema SET version=2")
                version = 2
            if version == 2:
                previous_sequence = db.execute("SELECT seq FROM sqlite_sequence WHERE name='training_games'").fetchone()
                db.execute("ALTER TABLE training_games RENAME TO match_games")
                db.execute("ALTER TABLE training_lineups RENAME TO match_lineups")
                db.execute("ALTER TABLE training_photos RENAME TO match_photos")
                db.execute("ALTER TABLE training_results RENAME TO match_results")
                db.execute("ALTER TABLE training_stats RENAME TO match_stats")
                db.execute("CREATE TABLE match_games_new (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, encounter_id INTEGER, number INTEGER NOT NULL, status TEXT NOT NULL CHECK(status IN ('preparing','playing','finished','void')), blue_side TEXT NOT NULL CHECK(blue_side IN ('a','b')), winner TEXT CHECK(winner IN ('a','b')), result_actor INTEGER, result_at INTEGER, void_reason TEXT, created_at INTEGER NOT NULL, confirmed_a INTEGER NOT NULL DEFAULT 0, confirmed_b INTEGER NOT NULL DEFAULT 0, mode TEXT NOT NULL DEFAULT 'scrim' CHECK(mode IN ('scrim','inhouse')), result_state TEXT NOT NULL DEFAULT 'none' CHECK(result_state IN ('none','pending','disputed','confirmed','void')), proposed_winner TEXT, proposed_by INTEGER, proposed_side TEXT, FOREIGN KEY(guild_id,encounter_id) REFERENCES training_encounters(guild_id,id), UNIQUE(encounter_id,number), UNIQUE(guild_id,id))")
                db.execute("INSERT INTO match_games_new(id,guild_id,encounter_id,number,status,blue_side,winner,result_actor,result_at,void_reason,created_at,confirmed_a,confirmed_b,result_state) SELECT id,guild_id,encounter_id,number,status,blue_side,winner,result_actor,result_at,void_reason,created_at,confirmed_a,confirmed_b,CASE WHEN status='finished' THEN 'confirmed' WHEN status='void' THEN 'void' ELSE 'none' END FROM match_games")
                db.execute("DROP TABLE match_games")
                db.execute("ALTER TABLE match_games_new RENAME TO match_games")
                if previous_sequence:
                    updated = db.execute("UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name='match_games'", (previous_sequence[0],))
                    if not updated.rowcount:
                        db.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('match_games',?)", (previous_sequence[0],))
                db.execute("CREATE UNIQUE INDEX one_active_training_game ON match_games(encounter_id) WHERE status IN ('preparing','playing') AND encounter_id IS NOT NULL")
                db.execute("ALTER TABLE match_results ADD COLUMN action TEXT NOT NULL DEFAULT 'legacy_result'")
                db.execute("ALTER TABLE match_results ADD COLUMN request_key TEXT")
                db.execute("ALTER TABLE match_results ADD COLUMN related_report_id INTEGER")
                db.execute("ALTER TABLE training_controls ADD COLUMN report_id INTEGER")
                db.execute("CREATE UNIQUE INDEX match_result_request ON match_results(guild_id,request_key) WHERE request_key IS NOT NULL")
                db.execute("CREATE TABLE match_admin_actions (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, game_id INTEGER NOT NULL, actor_id INTEGER, action TEXT NOT NULL, details TEXT NOT NULL, created_at INTEGER NOT NULL, FOREIGN KEY(guild_id,game_id) REFERENCES match_games(guild_id,id))")
                db.execute("CREATE TABLE match_create_requests (guild_id INTEGER NOT NULL, request_key TEXT NOT NULL, game_id INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(guild_id,request_key), FOREIGN KEY(guild_id,game_id) REFERENCES match_games(guild_id,id))")
                db.execute("UPDATE training_schema SET version=3")
                violations = db.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise TrainingError("Migration found invalid existing references")
                version = 3
            if version == 3:
                db.execute("CREATE TABLE match_request_aliases (guild_id INTEGER NOT NULL, request_key TEXT NOT NULL, event_id INTEGER NOT NULL REFERENCES match_results(id), PRIMARY KEY(guild_id,request_key))")
                db.execute("INSERT INTO match_request_aliases(guild_id,request_key,event_id) SELECT guild_id,request_key,id FROM match_results WHERE request_key IS NOT NULL")
                db.execute("UPDATE training_schema SET version=4")
                version = 4
            if version == 4:
                db.execute("ALTER TABLE match_games ADD COLUMN is_test INTEGER NOT NULL DEFAULT 0 CHECK(is_test IN (0,1))")
                db.execute("UPDATE training_schema SET version=5")
                version = 5
            if version == 5:
                db.execute("ALTER TABLE match_games ADD COLUMN duration_seconds INTEGER CHECK(duration_seconds IS NULL OR duration_seconds BETWEEN 60 AND 21600)")
                db.execute("UPDATE training_schema SET version=6")

    def create_post(self, guild_id, author_id, channel_id, start_at, details, now=None):
        now = int(time.time()) if now is None else int(now)
        if int(start_at) <= now:
            raise TrainingError("Start must be in the future")
        with self.transaction() as db:
            if self.moderation and self.moderation.blocked(db, guild_id, author_id, now):
                raise TrainingError("Participation is temporarily suspended")
            return db.execute("INSERT INTO training_posts(guild_id,author_id,channel_id,start_at,expires_at,details,status) VALUES(?,?,?,?,?,?,'open')", (guild_id, author_id, channel_id, start_at, start_at, json.dumps(details, ensure_ascii=False))).lastrowid

    def set_post_message(self, guild_id, post_id, message_id):
        with self.transaction() as db:
            result = db.execute("UPDATE training_posts SET message_id=? WHERE guild_id=? AND id=?", (message_id, guild_id, post_id))
            if result.rowcount != 1:
                raise TrainingError("Publication not found")

    def post_by_message(self, guild_id, message_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM training_posts WHERE guild_id=? AND message_id=?", (guild_id, message_id)).fetchone()
            if not row:
                return None
            post = dict(row)
            post["signups"] = [dict(x) for x in db.execute("SELECT side,lane,user_id FROM training_post_signups WHERE post_id=? AND user_id IS NOT NULL ORDER BY side,lane", (post["id"],))]
            return post

    def get_post(self, guild_id, post_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM training_posts WHERE guild_id=? AND id=?", (guild_id, post_id)).fetchone()
            if not row:
                raise TrainingError("Publication not found")
            return dict(row)

    def list_posts(self, guild_id):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT * FROM training_posts WHERE guild_id=? AND status='open' ORDER BY start_at,id", (guild_id,))]

    def cancel_post(self, guild_id, post_id, actor, staff=False):
        with self.transaction() as db:
            post = db.execute("SELECT * FROM training_posts WHERE guild_id=? AND id=?", (guild_id, post_id)).fetchone()
            if not post or post["status"] != "open":
                raise TrainingError("Publication is not open")
            if not staff and actor != post["author_id"]:
                raise TrainingError("Only the author or staff can cancel this publication")
            db.execute("UPDATE training_posts SET status='cancelled' WHERE guild_id=? AND id=?", (guild_id, post_id))

    def signup(self, guild_id, post_id, user_id, side, lane, now=None):
        now = int(time.time()) if now is None else int(now)
        if side not in ("a", "b") or lane not in LANES:
            raise TrainingError("Invalid lineup slot")
        with self.transaction() as db:
            if self.moderation and self.moderation.blocked(db, guild_id, user_id, now):
                raise TrainingError("Participation is temporarily suspended")
            post = db.execute("SELECT * FROM training_posts WHERE guild_id=? AND id=?", (guild_id, post_id)).fetchone()
            if not post or post["status"] != "open" or post["expires_at"] <= now:
                raise TrainingError("Publication is not open")
            details = json.loads(post["details"])
            if details.get("side" if side == "a" else "looks_for") == "team":
                raise TrainingError("This side is reserved for a team")
            try:
                db.execute("INSERT INTO training_post_signups(post_id,side,lane,user_id) VALUES(?,?,?,?)", (post_id, side, lane, user_id))
            except sqlite3.IntegrityError as exc:
                raise TrainingError("Player or position is already signed up") from exc

    def leave_post(self, guild_id, post_id, user_id):
        with self.transaction() as db:
            post = db.execute("SELECT status FROM training_posts WHERE guild_id=? AND id=?", (guild_id, post_id)).fetchone()
            if not post or post["status"] != "open":
                raise TrainingError("Publication is not open")
            if not db.execute("DELETE FROM training_post_signups WHERE post_id=? AND user_id=?", (post_id, user_id)).rowcount:
                raise TrainingError("You are not signed up")

    def encounter_by_thread(self, guild_id, thread_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM training_encounters WHERE guild_id=? AND thread_id=?", (guild_id, thread_id)).fetchone()
            return dict(row) if row else None

    def get_encounter(self, guild_id, encounter_id):
        with self.transaction() as db:
            return dict(self._encounter(db, guild_id, encounter_id))

    def pending_proposal(self, guild_id, encounter_id):
        with self.transaction() as db:
            self._encounter(db, guild_id, encounter_id)
            row = db.execute("SELECT * FROM training_proposals WHERE guild_id=? AND encounter_id=? AND status='pending'", (guild_id, encounter_id)).fetchone()
            return dict(row) if row else None

    def match(self, guild_id, post_id, captain_b, now=None, team_b=None, lineup_a=None, lineup_b=None, team_a=None):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            if self.moderation and self.moderation.blocked(db, guild_id, captain_b, now):
                raise TrainingError("Participation is temporarily suspended")
            post = db.execute("SELECT * FROM training_posts WHERE guild_id=? AND id=?", (guild_id, post_id)).fetchone()
            if not post or post["status"] != "open" or post["expires_at"] <= now:
                raise TrainingError("Publication is not open")
            if post["author_id"] is None:
                raise TrainingError("Publication author is unavailable")
            if self.moderation and self.moderation.blocked(db, guild_id, post["author_id"], now):
                raise TrainingError("Participation is temporarily suspended")
            if post["author_id"] == captain_b:
                raise TrainingError("A representative cannot accept their own publication")
            db.execute("UPDATE training_posts SET status='matched' WHERE id=? AND guild_id=?", (post_id, guild_id))
            details = json.loads(post["details"])
            team_b = team_b or {}
            encounter_id = db.execute("INSERT INTO training_encounters(guild_id,post_id,captain_a,captain_b,status,last_activity,team_a_id,team_b_id,team_a_name,team_b_name) VALUES(?,?,?,?,'active',?,?,?,?,?)", (guild_id, post_id, post["author_id"], captain_b, now, details.get("team_id"), team_b.get("id"), details.get("team_name") or (team_a or {}).get("name"), team_b.get("name"))).lastrowid
            for side, roster in (("a", lineup_a or []), ("b", lineup_b or [])):
                for lane, user_id in zip(LANES, roster):
                    db.execute("INSERT OR IGNORE INTO training_post_signups(post_id,side,lane,user_id) VALUES(?,?,?,?)", (post_id, side, lane, user_id))
            return encounter_id

    def set_thread(self, guild_id, encounter_id, thread_id):
        with self.transaction() as db:
            result = db.execute("UPDATE training_encounters SET thread_id=? WHERE guild_id=? AND id=? AND status='active' AND thread_id IS NULL", (thread_id, guild_id, encounter_id))
            if result.rowcount != 1:
                raise TrainingError("Encounter unavailable or already has a thread")

    def replace_missing_thread(self, guild_id, encounter_id, old_thread_id):
        with self.transaction() as db:
            db.execute("UPDATE training_encounters SET thread_id=NULL WHERE guild_id=? AND id=? AND thread_id=?", (guild_id, encounter_id, old_thread_id))

    def bind_control(self, guild_id, encounter_id, message_id, game_id, proposal_id=None, report_id=None):
        with self.transaction() as db:
            self._encounter(db, guild_id, encounter_id)
            db.execute("INSERT INTO training_controls(guild_id,message_id,encounter_id,game_id,proposal_id,report_id) VALUES(?,?,?,?,?,?)", (guild_id, message_id, encounter_id, game_id, proposal_id, report_id))

    def get_control(self, guild_id, message_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM training_controls WHERE guild_id=? AND message_id=?", (guild_id, message_id)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _encounter(db, guild_id, encounter_id):
        row = db.execute("SELECT * FROM training_encounters WHERE guild_id=? AND id=?", (guild_id, encounter_id)).fetchone()
        if not row:
            raise TrainingError("Encounter not found")
        return row

    @staticmethod
    def _captain(encounter, actor):
        if actor is not None and actor == encounter["captain_a"]:
            return "a"
        if actor is not None and actor == encounter["captain_b"]:
            return "b"
        raise TrainingError("Only an encounter representative can do this")

    def prepare_game(self, guild_id, encounter_id, actor, blue_side="a", now=None):
        now = int(time.time()) if now is None else int(now)
        if blue_side not in ("a", "b"):
            raise TrainingError("Invalid blue side")
        with self.transaction() as db:
            encounter = self._encounter(db, guild_id, encounter_id)
            self._captain(encounter, actor)
            if encounter["status"] != "active":
                raise TrainingError("Encounter is closed")
            prior = db.execute("SELECT COUNT(*) FROM match_games WHERE encounter_id=?", (encounter_id,)).fetchone()[0]
            if prior:
                previous = db.execute("SELECT id FROM match_games WHERE encounter_id=? ORDER BY number DESC LIMIT 1", (encounter_id,)).fetchone()[0]
                proposal = db.execute("SELECT id FROM training_proposals WHERE encounter_id=? AND previous_game_id=? AND status='accepted'", (encounter_id, previous)).fetchone()
                if not proposal:
                    raise TrainingError("Both sides must accept another game")
                db.execute("UPDATE training_proposals SET status='consumed' WHERE id=?", (proposal[0],))
            number = db.execute("SELECT COALESCE(MAX(number),0)+1 FROM match_games WHERE encounter_id=?", (encounter_id,)).fetchone()[0]
            try:
                game_id = db.execute("INSERT INTO match_games(guild_id,encounter_id,number,status,blue_side,created_at) VALUES(?,?,?,'preparing',?,?)", (guild_id, encounter_id, number, blue_side, now)).lastrowid
            except sqlite3.IntegrityError as exc:
                raise TrainingError("Another game is already active") from exc
            if not prior:
                db.execute("INSERT INTO match_lineups(game_id,side,lane,user_id) SELECT ?,side,lane,user_id FROM training_post_signups WHERE post_id=? AND user_id IS NOT NULL", (game_id, encounter["post_id"]))
            else:
                db.execute("INSERT INTO match_lineups(game_id,side,lane,user_id) SELECT ?,side,lane,user_id FROM match_lineups WHERE game_id=? AND user_id IS NOT NULL", (game_id, previous))
            db.execute("UPDATE training_encounters SET last_activity=? WHERE id=?", (now, encounter_id))
            return game_id

    def set_slot(self, guild_id, game_id, actor, side, lane, user_id):
        if side not in ("a", "b") or lane not in LANES or not user_id:
            raise TrainingError("Invalid lineup slot")
        with self.transaction() as db:
            if self.moderation and self.moderation.blocked(db, guild_id, user_id):
                raise TrainingError("Participation is temporarily suspended")
            game = db.execute("SELECT * FROM match_games WHERE guild_id=? AND id=?", (guild_id, game_id)).fetchone()
            if not game or game["status"] != "preparing":
                raise TrainingError("Game is not being prepared")
            encounter = self._encounter(db, guild_id, game["encounter_id"])
            if encounter["status"] != "active":
                raise TrainingError("Encounter is closed")
            if self._captain(encounter, actor) != side:
                raise TrainingError("Only your own side can be edited")
            previous = db.execute("SELECT side,lane FROM match_lineups WHERE game_id=? AND user_id=?", (game_id, user_id)).fetchone()
            if previous and previous["side"] != side:
                raise TrainingError("A player cannot occupy multiple slots")
            if previous and previous["lane"] != lane:
                db.execute("DELETE FROM match_lineups WHERE game_id=? AND side=? AND lane=?", (game_id, side, previous["lane"]))
            try:
                db.execute("INSERT INTO match_lineups(game_id,side,lane,user_id) VALUES(?,?,?,?) ON CONFLICT(game_id,side,lane) DO UPDATE SET user_id=excluded.user_id", (game_id, side, lane, user_id))
            except sqlite3.IntegrityError as exc:
                raise TrainingError("A player cannot occupy multiple slots") from exc
            column = "confirmed_a" if side == "a" else "confirmed_b"
            db.execute("UPDATE match_games SET " + column + "=0 WHERE id=?", (game_id,))
            db.execute("UPDATE training_encounters SET last_activity=? WHERE id=?", (int(time.time()), encounter["id"]))

    def set_blue_side(self, guild_id, game_id, actor, blue_side):
        if blue_side not in ("a", "b"):
            raise TrainingError("Invalid blue side")
        with self.transaction() as db:
            game = db.execute("SELECT * FROM match_games WHERE guild_id=? AND id=?", (guild_id, game_id)).fetchone()
            if not game or game["status"] != "preparing":
                raise TrainingError("Game is not being prepared")
            encounter = self._encounter(db, guild_id, game["encounter_id"])
            if encounter["status"] != "active":
                raise TrainingError("Encounter is closed")
            self._captain(encounter, actor)
            db.execute("UPDATE match_games SET blue_side=? WHERE guild_id=? AND id=?", (blue_side, guild_id, game_id))
            db.execute("UPDATE match_games SET confirmed_a=0,confirmed_b=0 WHERE guild_id=? AND id=?", (guild_id, game_id))
            db.execute("UPDATE training_encounters SET last_activity=? WHERE id=?", (int(time.time()), game["encounter_id"]))

    def clear_slot(self, guild_id, game_id, actor, lane):
        if lane not in LANES:
            raise TrainingError("Invalid lineup slot")
        with self.transaction() as db:
            game = db.execute("SELECT * FROM match_games WHERE guild_id=? AND id=?", (guild_id, game_id)).fetchone()
            if not game or game["status"] != "preparing":
                raise TrainingError("Game is not being prepared")
            encounter = self._encounter(db, guild_id, game["encounter_id"])
            if encounter["status"] != "active":
                raise TrainingError("Encounter is closed")
            side = self._captain(encounter, actor)
            db.execute("DELETE FROM match_lineups WHERE game_id=? AND side=? AND lane=?", (game_id, side, lane))
            column = "confirmed_a" if side == "a" else "confirmed_b"
            db.execute("UPDATE match_games SET " + column + "=0 WHERE id=?", (game_id,))
            db.execute("UPDATE training_encounters SET last_activity=? WHERE id=?", (int(time.time()), encounter["id"]))

    def start_game(self, guild_id, game_id, actor):
        with self.transaction() as db:
            game = db.execute("SELECT * FROM match_games WHERE guild_id=? AND id=?", (guild_id, game_id)).fetchone()
            if not game or game["status"] != "preparing":
                raise TrainingError("Game is not being prepared")
            encounter = self._encounter(db, guild_id, game["encounter_id"])
            if encounter["status"] != "active":
                raise TrainingError("Encounter is closed")
            side = self._captain(encounter, actor)
            if db.execute("SELECT COUNT(*) FROM match_lineups WHERE game_id=? AND user_id IS NOT NULL", (game_id,)).fetchone()[0] != 10:
                raise TrainingError("Both lineups must have five players")
            if self.moderation and any(self.moderation.blocked(db, guild_id, row[0]) for row in db.execute("SELECT user_id FROM match_lineups WHERE game_id=? AND user_id IS NOT NULL", (game_id,))):
                raise TrainingError("A lineup contains a suspended player")
            column = "confirmed_a" if side == "a" else "confirmed_b"
            db.execute("UPDATE match_games SET " + column + "=1 WHERE id=?", (game_id,))
            db.execute("UPDATE training_encounters SET last_activity=? WHERE id=?", (int(time.time()), game["encounter_id"]))
            confirmations = db.execute("SELECT confirmed_a,confirmed_b FROM match_games WHERE id=?", (game_id,)).fetchone()
            if all(confirmations):
                db.execute("UPDATE match_games SET status='playing' WHERE id=?", (game_id,))
                return True
            return False

    def close_encounter(self, guild_id, encounter_id, actor, staff=False, now=None):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            encounter = self._encounter(db, guild_id, encounter_id)
            if not staff:
                self._captain(encounter, actor)
            db.execute("UPDATE training_encounters SET status='closed',last_activity=? WHERE id=?", (now, encounter_id))
            db.execute("UPDATE training_proposals SET status='expired' WHERE encounter_id=? AND status IN ('pending','accepted')", (encounter_id,))
            if staff:
                if self.moderation:
                    db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'encounter_close',?,?)", (guild_id, actor, str(encounter_id), now))
                game = db.execute("SELECT id FROM match_games WHERE guild_id=? AND encounter_id=? ORDER BY number DESC LIMIT 1", (guild_id, encounter_id)).fetchone()
                if game:
                    db.execute("INSERT INTO match_admin_actions(guild_id,game_id,actor_id,action,details,created_at) VALUES(?,?,?,'close_encounter','{}',?)", (guild_id, game[0], actor, now))

    def reopen_encounter(self, guild_id, encounter_id, actor, staff=False, now=None):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            encounter = self._encounter(db, guild_id, encounter_id)
            if not staff:
                self._captain(encounter, actor)
            if not encounter["captain_a"] or not encounter["captain_b"]:
                raise TrainingError("Encounter needs both representatives")
            db.execute("UPDATE training_encounters SET status='active',last_activity=? WHERE id=?", (now, encounter_id))
            if staff and self.moderation:
                db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'encounter_reopen',?,?)", (guild_id, actor, str(encounter_id), now))

    def replace_representative(self, guild_id, encounter_id, side, user_id):
        if side not in ("a", "b") or not user_id:
            raise TrainingError("Invalid representative")
        with self.transaction() as db:
            encounter = self._encounter(db, guild_id, encounter_id)
            other = encounter["captain_b" if side == "a" else "captain_a"]
            if user_id == other:
                raise TrainingError("Representatives must be different")
            column = "captain_a" if side == "a" else "captain_b"
            db.execute("UPDATE training_encounters SET " + column + "=? WHERE id=?", (user_id, encounter_id))
            db.execute("UPDATE training_proposals SET status='expired' WHERE encounter_id=? AND status IN ('pending','accepted')", (encounter_id,))
            db.execute("UPDATE match_games SET confirmed_a=0,confirmed_b=0 WHERE encounter_id=? AND status='preparing'", (encounter_id,))

    def void_game(self, guild_id, game_id, actor, reason, staff=False, now=None):
        now = int(time.time()) if now is None else int(now)
        if not reason.strip():
            raise TrainingError("A cancellation reason is required")
        with self.transaction() as db:
            game = db.execute("SELECT * FROM match_games WHERE guild_id=? AND id=?", (guild_id, game_id)).fetchone()
            if not game or game["status"] != "preparing":
                raise TrainingError("Game cannot be cancelled")
            if not staff:
                self._captain(self._encounter(db, guild_id, game["encounter_id"]), actor)
            db.execute("INSERT INTO match_results(guild_id,game_id,actor_id,old_winner,new_winner,reason,created_at,action) VALUES(?,?,?,NULL,'',?,?,'training_void')", (guild_id, game_id, actor, reason, now))
            db.execute("UPDATE match_games SET status='void',result_state='void',result_actor=?,result_at=?,void_reason=? WHERE id=?", (actor, now, reason, game_id))
            if staff:
                db.execute("INSERT INTO match_admin_actions(guild_id,game_id,actor_id,action,details,created_at) VALUES(?,?,?,'training_void',?,?)", (guild_id, game_id, actor, json.dumps({"reason": reason}), now))
            db.execute("UPDATE training_encounters SET last_activity=? WHERE id=?", (now, game["encounter_id"]))

    def propose(self, guild_id, encounter_id, actor, expires_at, now=None):
        now = int(time.time()) if now is None else int(now)
        if expires_at <= now:
            raise TrainingError("Proposal must expire in the future")
        with self.transaction() as db:
            encounter = self._encounter(db, guild_id, encounter_id)
            side = self._captain(encounter, actor)
            if encounter["status"] != "active":
                raise TrainingError("Encounter is closed")
            last = db.execute("SELECT id,status FROM match_games WHERE encounter_id=? ORDER BY number DESC LIMIT 1", (encounter_id,)).fetchone()
            if not last or last["status"] not in ("finished", "void"):
                raise TrainingError("Finish the current game first")
            try:
                proposal_id = db.execute("INSERT INTO training_proposals(guild_id,encounter_id,accepted_a,accepted_b,expires_at,status,previous_game_id) VALUES(?,?,?,?,?,'pending',?)", (guild_id, encounter_id, int(side == "a"), int(side == "b"), expires_at, last["id"])).lastrowid
                db.execute("UPDATE training_encounters SET last_activity=? WHERE id=?", (now, encounter_id))
                return proposal_id
            except sqlite3.IntegrityError as exc:
                raise TrainingError("A proposal already exists") from exc

    def respond(self, guild_id, proposal_id, actor, accept, now=None):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            proposal = db.execute("SELECT * FROM training_proposals WHERE guild_id=? AND id=?", (guild_id, proposal_id)).fetchone()
            if not proposal or proposal["status"] != "pending" or proposal["expires_at"] <= now:
                raise TrainingError("Proposal is not active")
            encounter = self._encounter(db, guild_id, proposal["encounter_id"])
            latest = db.execute("SELECT id FROM match_games WHERE encounter_id=? ORDER BY number DESC LIMIT 1", (encounter["id"],)).fetchone()
            if not latest or proposal["previous_game_id"] != latest[0]:
                raise TrainingError("Proposal belongs to an earlier game")
            side = self._captain(encounter, actor)
            db.execute("UPDATE training_encounters SET last_activity=? WHERE id=?", (now, encounter["id"]))
            if not accept:
                db.execute("UPDATE training_proposals SET status='declined' WHERE id=?", (proposal_id,))
                return "declined"
            column = "accepted_a" if side == "a" else "accepted_b"
            db.execute("UPDATE training_proposals SET " + column + "=1 WHERE id=?", (proposal_id,))
            row = db.execute("SELECT accepted_a,accepted_b FROM training_proposals WHERE id=?", (proposal_id,)).fetchone()
            if all(row):
                previous = db.execute("SELECT * FROM match_games WHERE id=? AND encounter_id=?", (proposal["previous_game_id"], encounter["id"])).fetchone()
                if not previous or previous["status"] not in ("finished", "void"):
                    raise TrainingError("Finish the current game first")
                db.execute("UPDATE training_proposals SET status='consumed' WHERE id=?", (proposal_id,))
                game_id = db.execute("INSERT INTO match_games(guild_id,encounter_id,number,status,blue_side,created_at) VALUES(?,?,?,'preparing',?,?)", (guild_id, encounter["id"], previous["number"] + 1, previous["blue_side"], now)).lastrowid
                db.execute("INSERT INTO match_lineups(game_id,side,lane,user_id) SELECT ?,side,lane,user_id FROM match_lineups WHERE game_id=? AND user_id IS NOT NULL", (game_id, previous["id"]))
                return "accepted"
            return "pending"

    def history(self, guild_id, encounter_id):
        with self.transaction() as db:
            self._encounter(db, guild_id, encounter_id)
            games = []
            for row in db.execute("SELECT * FROM match_games WHERE guild_id=? AND encounter_id=? ORDER BY number", (guild_id, encounter_id)).fetchall():
                game = dict(row)
                game["lineups"] = [dict(x) for x in db.execute("SELECT side,lane,user_id FROM match_lineups WHERE game_id=? ORDER BY side,lane", (row["id"],))]
                game["photos"] = [dict(x) for x in db.execute("SELECT * FROM match_photos WHERE game_id=? AND guild_id=? ORDER BY id", (row["id"], guild_id))]
                game["stats"] = [dict(x) for x in db.execute("SELECT side,lane,stats FROM match_stats WHERE game_id=? ORDER BY side,lane", (row["id"],))]
                games.append(game)
            return games

    def expire(self, now=None, inactivity=86400):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            expired_posts = [dict(row) for row in db.execute("SELECT guild_id,channel_id,message_id FROM training_posts WHERE status='open' AND expires_at<=? AND message_id IS NOT NULL", (now,))]
            expired_controls = [dict(row) for row in db.execute("SELECT c.guild_id,e.thread_id AS channel_id,c.message_id FROM training_controls c JOIN training_encounters e ON e.id=c.encounter_id LEFT JOIN training_proposals p ON p.id=c.proposal_id WHERE (p.status='pending' AND p.expires_at<=?) OR (e.status='active' AND e.last_activity<=? AND NOT EXISTS (SELECT 1 FROM training_proposals p2 WHERE p2.encounter_id=e.id AND p2.status='pending' AND p2.expires_at>?))", (now, now-inactivity, now))]
            posts = db.execute("UPDATE training_posts SET status='expired' WHERE status='open' AND expires_at<=?", (now,)).rowcount
            proposals = db.execute("UPDATE training_proposals SET status='expired' WHERE status='pending' AND expires_at<=?", (now,)).rowcount
            encounters = db.execute("UPDATE training_encounters SET status='closed' WHERE status='active' AND last_activity<=? AND NOT EXISTS (SELECT 1 FROM training_proposals WHERE encounter_id=training_encounters.id AND status='pending')", (now-inactivity,)).rowcount
            return posts, proposals, encounters, expired_posts + expired_controls

    def delete_user(self, user_id):
        with self.transaction() as db:
            db.execute("UPDATE training_posts SET status='cancelled' WHERE author_id=? AND status='open'", (user_id,))
            db.execute("UPDATE training_posts SET author_id=NULL WHERE author_id=?", (user_id,))
            db.execute("DELETE FROM training_post_signups WHERE user_id=?", (user_id,))
            db.execute("UPDATE training_proposals SET status='expired' WHERE status IN ('pending','accepted') AND encounter_id IN (SELECT id FROM training_encounters WHERE captain_a=? OR captain_b=?)", (user_id, user_id))
            db.execute("UPDATE training_encounters SET status='closed' WHERE captain_a=? OR captain_b=?", (user_id, user_id))
            db.execute("UPDATE training_encounters SET captain_a=NULL WHERE captain_a=?", (user_id,))
            db.execute("UPDATE training_encounters SET captain_b=NULL WHERE captain_b=?", (user_id,))
            db.execute("UPDATE match_lineups SET user_id=NULL WHERE user_id=?", (user_id,))
            db.execute("UPDATE match_games SET result_actor=NULL WHERE result_actor=?", (user_id,))
            db.execute("UPDATE match_games SET proposed_by=NULL WHERE proposed_by=?", (user_id,))
            db.execute("UPDATE match_results SET actor_id=NULL WHERE actor_id=?", (user_id,))
            db.execute("UPDATE match_photos SET actor_id=NULL WHERE actor_id=?", (user_id,))
            db.execute("UPDATE match_admin_actions SET actor_id=NULL WHERE actor_id=?", (user_id,))
            for row in db.execute("SELECT guild_id,request_key,payload FROM match_create_requests").fetchall():
                if any(player[2] == user_id for player in json.loads(row["payload"])):
                    db.execute("UPDATE match_create_requests SET payload='[]' WHERE guild_id=? AND request_key=?", (row["guild_id"], row["request_key"]))
