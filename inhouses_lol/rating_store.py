"""Transactional competitive rating snapshots and deterministic replay."""

import json
import hashlib
import sqlite3
import tempfile
import uuid
from contextlib import closing, contextmanager
from pathlib import Path


class RatingStore:
    def __init__(self, path, rules_factory, rate_match):
        self.path = Path(path)
        self.rules_factory = rules_factory
        self.rate_match = rate_match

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
            db.execute("CREATE TABLE IF NOT EXISTS rating_schema(version INTEGER NOT NULL)")
            row = db.execute("SELECT version FROM rating_schema").fetchone()
            if row and row[0] > 6:
                raise ValueError("Unsupported rating schema")
            if not row:
                for sql in (
                "CREATE TABLE rating_rules(id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,scope_id INTEGER NOT NULL,version INTEGER NOT NULL,parameters TEXT NOT NULL,UNIQUE(guild_id,scope_id,version))",
                "CREATE TABLE rating_queue_config(guild_id INTEGER NOT NULL,queue_id INTEGER NOT NULL,scope_id INTEGER NOT NULL,PRIMARY KEY(guild_id,queue_id))",
                "CREATE TABLE rating_players(guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,token TEXT NOT NULL,PRIMARY KEY(guild_id,user_id),UNIQUE(guild_id,token))",
                "CREATE TABLE rating_games(guild_id INTEGER NOT NULL,game_id INTEGER NOT NULL,scope_id INTEGER NOT NULL,rule_id INTEGER NOT NULL,PRIMARY KEY(guild_id,game_id),FOREIGN KEY(guild_id,game_id) REFERENCES match_games(guild_id,id),FOREIGN KEY(rule_id) REFERENCES rating_rules(id))",
                "CREATE TABLE rating_participants(game_id INTEGER NOT NULL,token TEXT NOT NULL,side TEXT NOT NULL,lane TEXT NOT NULL,PRIMARY KEY(game_id,token),FOREIGN KEY(game_id) REFERENCES match_games(id))",
                "CREATE TABLE rating_movements(guild_id INTEGER NOT NULL,scope_id INTEGER NOT NULL,game_id INTEGER NOT NULL,token TEXT NOT NULL,side TEXT NOT NULL,before REAL NOT NULL,delta REAL NOT NULL,after REAL NOT NULL,PRIMARY KEY(guild_id,scope_id,game_id,token))",
                "CREATE TABLE rating_profiles(guild_id INTEGER NOT NULL,scope_id INTEGER NOT NULL,token TEXT NOT NULL,rating REAL NOT NULL,games INTEGER NOT NULL,wins INTEGER NOT NULL,losses INTEGER NOT NULL,streak INTEGER NOT NULL,PRIMARY KEY(guild_id,scope_id,token))",
                "CREATE TABLE rating_revisions(guild_id INTEGER NOT NULL,scope_id INTEGER NOT NULL,revision INTEGER NOT NULL,PRIMARY KEY(guild_id,scope_id))",
                ):
                    db.execute(sql)
                db.execute("INSERT INTO rating_schema VALUES(1)")
            if not row or row[0] == 1:
                db.execute("CREATE TABLE rating_boards(guild_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,message_id INTEGER NOT NULL,scope_id INTEGER NOT NULL,page INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(guild_id,message_id))")
                db.execute("UPDATE rating_schema SET version=2")
            if not row or row[0] <= 2:
                db.execute("CREATE TABLE rating_result_messages(guild_id INTEGER NOT NULL,game_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,message_id INTEGER NOT NULL,PRIMARY KEY(guild_id,game_id),FOREIGN KEY(guild_id,game_id) REFERENCES match_games(guild_id,id))")
                db.execute("UPDATE rating_schema SET version=3")
            if not row or row[0] <= 3:
                db.execute("CREATE TABLE rating_movement_versions(guild_id INTEGER NOT NULL,scope_id INTEGER NOT NULL,revision INTEGER NOT NULL,game_id INTEGER NOT NULL,token TEXT NOT NULL,old_values TEXT,new_values TEXT,PRIMARY KEY(guild_id,scope_id,revision,game_id,token))")
                db.execute("UPDATE rating_schema SET version=4")
            if not row or row[0] <= 4:
                db.execute("CREATE TABLE rating_checkpoints(guild_id INTEGER NOT NULL,scope_id INTEGER NOT NULL,token TEXT NOT NULL,played_at INTEGER NOT NULL,game_id INTEGER NOT NULL,rating REAL NOT NULL,games INTEGER NOT NULL,wins INTEGER NOT NULL,losses INTEGER NOT NULL,streak INTEGER NOT NULL,PRIMARY KEY(guild_id,scope_id,token,played_at,game_id))")
                db.execute("CREATE INDEX rating_checkpoint_chrono ON rating_checkpoints(guild_id,scope_id,played_at,game_id)")
                db.execute("CREATE INDEX rating_games_scope ON rating_games(guild_id,scope_id,game_id)")
                db.execute("CREATE INDEX match_games_chrono ON match_games(guild_id,created_at,id)")
                self._rebuild_checkpoints(db)
                db.execute("UPDATE rating_schema SET version=5")
            if not row or row[0] <= 5:
                db.execute("CREATE TABLE rating_dirty_messages(guild_id INTEGER NOT NULL,game_id INTEGER NOT NULL,revision INTEGER NOT NULL,PRIMARY KEY(guild_id,game_id))")
                db.execute("UPDATE rating_schema SET version=6")

    @staticmethod
    def _rebuild_checkpoints(db, guild_id=None, scope_id=None):
        if guild_id is None:
            db.execute("DELETE FROM rating_checkpoints")
            where, params = "", ()
        else:
            db.execute("DELETE FROM rating_checkpoints WHERE guild_id=? AND scope_id=?", (guild_id, scope_id))
            where, params = "WHERE m.guild_id=? AND m.scope_id=?", (guild_id, scope_id)
        sql = "SELECT m.guild_id,m.scope_id,m.token,m.game_id,m.side,m.after,g.created_at,g.winner FROM rating_movements m JOIN match_games g ON g.guild_id=m.guild_id AND g.id=m.game_id " + where + " ORDER BY m.guild_id,m.scope_id,g.created_at,g.id"
        state = {}
        for row in db.execute(sql, params):
            key = row["guild_id"], row["scope_id"], row["token"]
            games, wins, losses, streak = state.get(key, (0, 0, 0, 0))
            won = row["side"] == row["winner"]
            games, wins, losses = games + 1, wins + int(won), losses + int(not won)
            streak = max(0, streak) + 1 if won else min(0, streak) - 1
            state[key] = games, wins, losses, streak
            db.execute("INSERT INTO rating_checkpoints VALUES(?,?,?,?,?,?,?,?,?,?)", (row["guild_id"], row["scope_id"], row["token"], row["created_at"], row["game_id"], row["after"], games, wins, losses, streak))

    def _rules(self, db, guild_id, scope_id):
        row = db.execute("SELECT * FROM rating_rules WHERE guild_id=? AND scope_id=? ORDER BY version DESC LIMIT 1", (guild_id, scope_id)).fetchone()
        if row:
            return row
        rule = self.rules_factory()
        parameters = json.dumps(vars(rule), sort_keys=True, separators=(",", ":"))
        rule_id = db.execute("INSERT INTO rating_rules(guild_id,scope_id,version,parameters) VALUES(?,?,1,?)", (guild_id, scope_id, parameters)).lastrowid
        return db.execute("SELECT * FROM rating_rules WHERE id=?", (rule_id,)).fetchone()

    def configure(self, guild_id, scope_id, initial, k, placement_k, placement_games, scale=400, actor_id=None):
        rules = self.rules_factory(initial=float(initial), k=float(k), placement_k=float(placement_k), placement_games=int(placement_games), scale=float(scale))
        with self.transaction() as db:
            current = self._rules(db, guild_id, scope_id)
            rule_id = db.execute("INSERT INTO rating_rules(guild_id,scope_id,version,parameters) VALUES(?,?,?,?)", (guild_id, scope_id, current["version"] + 1, json.dumps(vars(rules), sort_keys=True, separators=(",", ":")))).lastrowid
            if actor_id is not None:
                db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'rating_config',?,CAST(strftime('%s','now') AS INTEGER))", (guild_id, actor_id, json.dumps({"scope": scope_id, "rule_id": rule_id})))
            return rule_id

    def set_queue_scope(self, guild_id, queue_id, independent, actor_id=None, expected_revision=None):
        with self.transaction() as db:
            queue = db.execute("SELECT config_revision FROM inhouse_queues WHERE guild_id=? AND id=? AND deleted=0", (guild_id, queue_id)).fetchone()
            if not queue:
                raise ValueError("Queue not found")
            if expected_revision is not None and queue[0] != expected_revision:
                raise ValueError("Queue settings changed; refresh the panel")
            scope = queue_id if independent else 0
            self._rules(db, guild_id, scope)
            db.execute("INSERT INTO rating_queue_config VALUES(?,?,?) ON CONFLICT(guild_id,queue_id) DO UPDATE SET scope_id=excluded.scope_id", (guild_id, queue_id, scope))
            db.execute("UPDATE inhouse_queues SET config_revision=config_revision+1 WHERE guild_id=? AND id=?", (guild_id, queue_id))
            if actor_id is not None:
                db.execute("INSERT INTO moderation_actions(guild_id,actor_id,action,reason,created_at) VALUES(?,?,'rating_scope',?,CAST(strftime('%s','now') AS INTEGER))", (guild_id, actor_id, json.dumps({"queue_id": queue_id, "scope": scope})))

    def matchmaking_snapshot_in_transaction(self, db, guild_id, queue_id, user_ids):
        row = db.execute("SELECT scope_id FROM rating_queue_config WHERE guild_id=? AND queue_id=?", (guild_id, queue_id)).fetchone()
        scope = row[0] if row else 0
        rules = self._rules(db, guild_id, scope)
        revision = db.execute("SELECT revision FROM rating_revisions WHERE guild_id=? AND scope_id=?", (guild_id, scope)).fetchone()
        initial = self.rules_factory(**json.loads(rules["parameters"])).initial
        values = {}
        for user_id in user_ids:
            value = db.execute("SELECT s.rating FROM rating_players p JOIN rating_profiles s ON s.guild_id=p.guild_id AND s.token=p.token WHERE p.guild_id=? AND p.user_id=? AND s.scope_id=?", (guild_id, user_id, scope)).fetchone()
            values[user_id] = value[0] if value else initial
        return {"scope": scope, "rule_id": rules["id"], "revision": revision[0] if revision else 0, "ratings": values}

    def matchmaking_snapshot(self, guild_id, queue_id, user_ids):
        with self.transaction() as db:
            return self.matchmaking_snapshot_in_transaction(db, guild_id, queue_id, user_ids)

    def current_settings(self, guild_id, scope_id=0, queue_id=None):
        with self.transaction() as db:
            rules = db.execute("SELECT version,parameters FROM rating_rules WHERE guild_id=? AND scope_id=? ORDER BY version DESC LIMIT 1", (guild_id, scope_id)).fetchone()
            row = db.execute("SELECT scope_id FROM rating_queue_config WHERE guild_id=? AND queue_id=?", (guild_id, queue_id)).fetchone() if queue_id else None
            values = json.loads(rules["parameters"]) if rules else vars(self.rules_factory())
            return {"scope": scope_id, "queue_id": queue_id, "independent": bool(row and row[0]), "version": rules["version"] if rules else 0, **values}

    def game_movements(self, guild_id, game_id):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT p.user_id,m.side,m.before,m.delta,m.after FROM rating_movements m LEFT JOIN rating_players p ON p.guild_id=m.guild_id AND p.token=m.token WHERE m.guild_id=? AND m.game_id=? ORDER BY m.side,p.user_id", (guild_id, game_id))]

    def game_ratings(self, guild_id, game_id):
        with self.transaction() as db:
            game = db.execute("SELECT s.scope_id,r.parameters FROM rating_games s JOIN rating_rules r ON r.id=s.rule_id WHERE s.guild_id=? AND s.game_id=?", (guild_id, game_id)).fetchone()
            if not game:
                return {}
            initial = self.rules_factory(**json.loads(game["parameters"])).initial
            rows = db.execute("SELECT p.user_id,COALESCE(s.rating,?) AS rating FROM rating_participants x JOIN rating_players p ON p.guild_id=? AND p.token=x.token LEFT JOIN rating_profiles s ON s.guild_id=p.guild_id AND s.token=p.token AND s.scope_id=? WHERE x.game_id=?", (initial, guild_id, game["scope_id"], game_id))
            return {row["user_id"]: row["rating"] for row in rows}

    def snapshot(self, db, guild_id, queue_id, game_id, lineup, test_mode, reserved_scope=None, reserved_rule=None):
        if test_mode:
            return
        existing = db.execute("SELECT 1 FROM rating_games WHERE guild_id=? AND game_id=?", (guild_id, game_id)).fetchone()
        if existing:
            return
        if reserved_scope is not None and reserved_rule is not None:
            scope_id = reserved_scope
            rules = db.execute("SELECT * FROM rating_rules WHERE id=? AND guild_id=? AND scope_id=?", (reserved_rule, guild_id, scope_id)).fetchone()
            if not rules:
                raise ValueError("Reserved rating rules are unavailable")
        else:
            # Reservations created before this migration have no saved rules.
            row = db.execute("SELECT scope_id FROM rating_queue_config WHERE guild_id=? AND queue_id=?", (guild_id, queue_id)).fetchone()
            scope_id = row[0] if row else 0
            rules = self._rules(db, guild_id, scope_id)
        db.execute("INSERT INTO rating_games VALUES(?,?,?,?)", (guild_id, game_id, scope_id, rules["id"]))
        for player in lineup:
            row = db.execute("SELECT token FROM rating_players WHERE guild_id=? AND user_id=?", (guild_id, player["user_id"])).fetchone()
            token = row[0] if row else uuid.uuid4().hex
            if not row:
                db.execute("INSERT INTO rating_players VALUES(?,?,?)", (guild_id, player["user_id"], token))
            db.execute("INSERT INTO rating_participants VALUES(?,?,?,?)", (game_id, token, player["side"], player["lane"]))

    def rebuild_full(self, db, guild_id, game_id):
        snapshot = db.execute("SELECT scope_id FROM rating_games WHERE guild_id=? AND game_id=?", (guild_id, game_id)).fetchone()
        if not snapshot:
            return
        scope = snapshot[0]
        old = {(row["game_id"], row["token"]): (row["before"], row["delta"], row["after"]) for row in db.execute("SELECT game_id,token,before,delta,after FROM rating_movements WHERE guild_id=? AND scope_id=?", (guild_id, scope))}
        games = db.execute("SELECT g.id,g.winner,r.parameters FROM rating_games s JOIN match_games g ON g.id=s.game_id AND g.guild_id=s.guild_id JOIN rating_rules r ON r.id=s.rule_id WHERE s.guild_id=? AND s.scope_id=? AND g.status='finished' AND g.result_state='confirmed' AND g.mode='inhouse' AND g.is_test=0 ORDER BY g.created_at,g.id", (guild_id, scope)).fetchall()
        db.execute("DELETE FROM rating_movements WHERE guild_id=? AND scope_id=?", (guild_id, scope))
        db.execute("DELETE FROM rating_profiles WHERE guild_id=? AND scope_id=?", (guild_id, scope))
        profiles = {}
        for game in games:
            rules = self.rules_factory(**json.loads(game["parameters"]))
            lineup = [(p["token"], p["side"]) for p in db.execute("SELECT token,side FROM rating_participants WHERE game_id=? ORDER BY side,lane", (game["id"],))]
            ratings = {key: value["rating"] for key, value in profiles.items()}
            counts = {key: value["games"] for key, value in profiles.items()}
            changes = self.rate_match(lineup, game["winner"], ratings, counts, rules)
            for token, side in lineup:
                profile = profiles.setdefault(token, {"rating": rules.initial, "games": 0, "wins": 0, "losses": 0, "streak": 0})
                before = profile["rating"]
                after = round(before + changes[token], 6)
                won = side == game["winner"]
                profile["rating"], profile["games"] = after, profile["games"] + 1
                profile["wins" if won else "losses"] += 1
                streak = profile["streak"]
                profile["streak"] = max(0, streak) + 1 if won else min(0, streak) - 1
                db.execute("INSERT INTO rating_movements VALUES(?,?,?,?,?,?,?,?)", (guild_id, scope, game["id"], token, side, before, changes[token], after))
        for token, p in profiles.items():
            db.execute("INSERT INTO rating_profiles VALUES(?,?,?,?,?,?,?,?)", (guild_id, scope, token, p["rating"], p["games"], p["wins"], p["losses"], p["streak"]))
        db.execute("INSERT INTO rating_revisions VALUES(?,?,1) ON CONFLICT(guild_id,scope_id) DO UPDATE SET revision=revision+1", (guild_id, scope))
        revision = db.execute("SELECT revision FROM rating_revisions WHERE guild_id=? AND scope_id=?", (guild_id, scope)).fetchone()[0]
        current = {(row["game_id"], row["token"]): (row["before"], row["delta"], row["after"]) for row in db.execute("SELECT game_id,token,before,delta,after FROM rating_movements WHERE guild_id=? AND scope_id=?", (guild_id, scope))}
        changed = set()
        for key in old.keys() | current.keys():
            before, after = old.get(key), current.get(key)
            if before != after:
                changed.add(key[0])
                db.execute("INSERT INTO rating_movement_versions VALUES(?,?,?,?,?,?,?)", (guild_id, scope, revision, key[0], key[1], json.dumps(before) if before else None, json.dumps(after) if after else None))
        self._mark_dirty(db, guild_id, revision, changed)
        self._rebuild_checkpoints(db, guild_id, scope)

    def repair_scope(self, guild_id, scope_id):
        """Rebuild an entire scope as an explicit repair operation."""
        with self.transaction() as db:
            game = db.execute("SELECT game_id FROM rating_games WHERE guild_id=? AND scope_id=? ORDER BY game_id LIMIT 1", (guild_id, scope_id)).fetchone()
            if game:
                self.rebuild_full(db, guild_id, game[0])

    def verify_scope(self, guild_id, scope_id):
        """Compare a consistent temporary copy with a complete replay."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "verify.sqlite3"
            with closing(sqlite3.connect(str(self.path))) as source, closing(sqlite3.connect(str(path))) as dest:
                source.backup(dest)
            copy = RatingStore(path, self.rules_factory, self.rate_match)
            def digest():
                result = hashlib.sha256()
                with copy.transaction() as db:
                    for table, order in (("rating_movements", "game_id,token"), ("rating_profiles", "token"), ("rating_checkpoints", "token,played_at,game_id")):
                        for row in db.execute(f"SELECT * FROM {table} WHERE guild_id=? AND scope_id=? ORDER BY {order}", (guild_id, scope_id)):
                            result.update(repr(tuple(row)).encode("utf-8"))
                return result.digest()
            before = digest()
            copy.repair_scope(guild_id, scope_id)
            return before == digest()

    def rebuild(self, db, guild_id, game_id):
        """Recompute the affected chronological suffix, leaving earlier rows intact."""
        target = db.execute("SELECT s.scope_id,g.created_at FROM rating_games s JOIN match_games g ON g.guild_id=s.guild_id AND g.id=s.game_id WHERE s.guild_id=? AND s.game_id=?", (guild_id, game_id)).fetchone()
        if not target:
            return set()
        scope, played_at = target["scope_id"], target["created_at"]
        old_query = "SELECT m.game_id,m.token,m.before,m.delta,m.after FROM match_games g INDEXED BY match_games_chrono CROSS JOIN rating_movements m WHERE g.guild_id=? AND (g.created_at,g.id)>=(?,?) AND m.guild_id=g.guild_id AND m.scope_id=? AND m.game_id=g.id"
        old = {(r["game_id"], r["token"]): (r["before"], r["delta"], r["after"]) for r in db.execute(old_query, (guild_id, played_at, game_id, scope))}
        touched = {token for _, token in old}
        db.executemany("DELETE FROM rating_movements WHERE guild_id=? AND scope_id=? AND game_id=?", ((guild_id, scope, gid) for gid in {key[0] for key in old}))
        db.execute("DELETE FROM rating_checkpoints WHERE guild_id=? AND scope_id=? AND (played_at,game_id)>=(?,?)", (guild_id, scope, played_at, game_id))
        state = {}

        def profile(token):
            if token not in state:
                row = db.execute("SELECT rating,games,wins,losses,streak FROM rating_checkpoints WHERE guild_id=? AND scope_id=? AND token=? AND (played_at,game_id)<(?,?) ORDER BY played_at DESC,game_id DESC LIMIT 1", (guild_id, scope, token, played_at, game_id)).fetchone()
                state[token] = dict(row) if row else None
            return state[token]

        games_query = "SELECT g.id,g.created_at,g.winner,r.parameters FROM match_games g INDEXED BY match_games_chrono CROSS JOIN rating_games s CROSS JOIN rating_rules r WHERE g.guild_id=? AND (g.created_at,g.id)>=(?,?) AND s.guild_id=g.guild_id AND s.game_id=g.id AND s.scope_id=? AND r.id=s.rule_id AND g.status='finished' AND g.result_state='confirmed' AND g.mode='inhouse' AND g.is_test=0 ORDER BY g.created_at,g.id"
        current = {}
        for game in db.execute(games_query, (guild_id, played_at, game_id, scope)):
            rules = self.rules_factory(**json.loads(game["parameters"]))
            lineup = [(p["token"], p["side"]) for p in db.execute("SELECT token,side FROM rating_participants WHERE game_id=? ORDER BY side,lane", (game["id"],))]
            for token, _ in lineup:
                if profile(token) is None:
                    state[token] = {"rating": rules.initial, "games": 0, "wins": 0, "losses": 0, "streak": 0}
            changes = self.rate_match(lineup, game["winner"], {p: state[p]["rating"] for p, _ in lineup}, {p: state[p]["games"] for p, _ in lineup}, rules)
            for token, side in lineup:
                touched.add(token)
                p = state[token]
                before, delta = p["rating"], changes[token]
                after = round(before + delta, 6)
                won = side == game["winner"]
                p["rating"], p["games"] = after, p["games"] + 1
                p["wins" if won else "losses"] += 1
                p["streak"] = max(0, p["streak"]) + 1 if won else min(0, p["streak"]) - 1
                db.execute("INSERT INTO rating_movements VALUES(?,?,?,?,?,?,?,?)", (guild_id, scope, game["id"], token, side, before, delta, after))
                db.execute("INSERT INTO rating_checkpoints VALUES(?,?,?,?,?,?,?,?,?,?)", (guild_id, scope, token, game["created_at"], game["id"], after, p["games"], p["wins"], p["losses"], p["streak"]))
                current[(game["id"], token)] = (before, delta, after)
        for token in touched:
            p = profile(token)
            db.execute("DELETE FROM rating_profiles WHERE guild_id=? AND scope_id=? AND token=?", (guild_id, scope, token))
            if p is not None:
                db.execute("INSERT INTO rating_profiles VALUES(?,?,?,?,?,?,?,?)", (guild_id, scope, token, p["rating"], p["games"], p["wins"], p["losses"], p["streak"]))
        db.execute("INSERT INTO rating_revisions VALUES(?,?,1) ON CONFLICT(guild_id,scope_id) DO UPDATE SET revision=revision+1", (guild_id, scope))
        revision = db.execute("SELECT revision FROM rating_revisions WHERE guild_id=? AND scope_id=?", (guild_id, scope)).fetchone()[0]
        changed = set()
        for key in old.keys() | current.keys():
            before, after = old.get(key), current.get(key)
            if before != after:
                changed.add(key[0])
                db.execute("INSERT INTO rating_movement_versions VALUES(?,?,?,?,?,?,?)", (guild_id, scope, revision, key[0], key[1], json.dumps(before) if before else None, json.dumps(after) if after else None))
        self._mark_dirty(db, guild_id, revision, changed)
        return changed

    @staticmethod
    def _mark_dirty(db, guild_id, revision, changed):
        for game_id in changed:
            db.execute("INSERT INTO rating_dirty_messages(guild_id,game_id,revision) SELECT ?,?,? WHERE EXISTS (SELECT 1 FROM rating_result_messages WHERE guild_id=? AND game_id=?) ON CONFLICT(guild_id,game_id) DO UPDATE SET revision=excluded.revision", (guild_id, game_id, revision, guild_id, game_id))

    def leaderboard(self, guild_id, scope_id=0, limit=20, offset=0):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT p.user_id,s.rating,s.games,s.wins,s.losses,s.streak, (SELECT l.lane FROM rating_checkpoints c JOIN match_lineups l ON l.game_id=c.game_id AND l.user_id=p.user_id WHERE c.guild_id=s.guild_id AND c.scope_id=s.scope_id AND c.token=s.token ORDER BY c.played_at DESC,c.game_id DESC LIMIT 1) AS last_lane FROM rating_profiles s JOIN rating_players p ON p.guild_id=s.guild_id AND p.token=s.token WHERE s.guild_id=? AND s.scope_id=? ORDER BY s.rating DESC,p.user_id LIMIT ? OFFSET ?", (guild_id, scope_id, max(1, min(limit, 25)), max(0, offset)))]

    def set_board(self, guild_id, channel_id, message_id, scope_id=0):
        with self.transaction() as db:
            db.execute("INSERT INTO rating_boards VALUES(?,?,?,?,0)", (guild_id, channel_id, message_id, scope_id))

    def board(self, guild_id, message_id, delta=0):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM rating_boards WHERE guild_id=? AND message_id=?", (guild_id, message_id)).fetchone()
            if not row:
                raise ValueError("Ranking board not found")
            count = db.execute("SELECT COUNT(*) FROM rating_profiles s JOIN rating_players p ON p.guild_id=s.guild_id AND p.token=s.token WHERE s.guild_id=? AND s.scope_id=?", (guild_id, row["scope_id"])).fetchone()[0]
            page = max(0, min((max(1, count) - 1) // 10, row["page"] + delta))
            db.execute("UPDATE rating_boards SET page=? WHERE guild_id=? AND message_id=?", (page, guild_id, message_id))
            return {**dict(row), "page": page}

    def boards(self, guild_id):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT * FROM rating_boards WHERE guild_id=?", (guild_id,))]

    def remove_board(self, guild_id, message_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM rating_boards WHERE guild_id=? AND message_id=?", (guild_id, message_id)).fetchone()
            if not row:
                raise ValueError("Ranking board not found")
            db.execute("DELETE FROM rating_boards WHERE guild_id=? AND message_id=?", (guild_id, message_id))
            return dict(row)

    def result_message(self, guild_id, game_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM rating_result_messages WHERE guild_id=? AND game_id=?", (guild_id, game_id)).fetchone()
            return dict(row) if row else None

    def set_result_message(self, guild_id, game_id, channel_id, message_id):
        with self.transaction() as db:
            db.execute("INSERT INTO rating_result_messages VALUES(?,?,?,?) ON CONFLICT(guild_id,game_id) DO UPDATE SET channel_id=excluded.channel_id,message_id=excluded.message_id", (guild_id, game_id, channel_id, message_id))

    def scope_result_messages(self, guild_id, game_id):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT m.*,d.revision FROM rating_result_messages m JOIN rating_dirty_messages d ON d.guild_id=m.guild_id AND d.game_id=m.game_id JOIN rating_games s ON s.guild_id=m.guild_id AND s.game_id=m.game_id WHERE m.guild_id=? AND s.scope_id=(SELECT scope_id FROM rating_games WHERE guild_id=? AND game_id=?) AND m.game_id<>?", (guild_id, guild_id, game_id, game_id))]

    def dirty_result(self, guild_id, game_id):
        with self.transaction() as db:
            row = db.execute("SELECT revision FROM rating_dirty_messages WHERE guild_id=? AND game_id=?", (guild_id, game_id)).fetchone()
            return row[0] if row else None

    def acknowledge_result(self, guild_id, game_id, revision):
        with self.transaction() as db:
            db.execute("DELETE FROM rating_dirty_messages WHERE guild_id=? AND game_id=? AND revision=?", (guild_id, game_id, revision))

    def dirty_results(self, guild_id):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT m.*,d.revision FROM rating_result_messages m JOIN rating_dirty_messages d ON d.guild_id=m.guild_id AND d.game_id=m.game_id WHERE m.guild_id=?", (guild_id,))]

    def profile(self, guild_id, user_id, scope_id=0, page=0):
        with self.transaction() as db:
            row = db.execute("SELECT s.* FROM rating_profiles s JOIN rating_players p ON p.guild_id=s.guild_id AND p.token=s.token WHERE s.guild_id=? AND s.scope_id=? AND p.user_id=?", (guild_id, scope_id, user_id)).fetchone()
            if not row:
                return None
            result = dict(row)
            result["history"] = [dict(x) for x in db.execute("SELECT m.* FROM rating_movements m JOIN match_games g ON g.id=m.game_id WHERE m.guild_id=? AND m.scope_id=? AND m.token=? ORDER BY g.created_at DESC,g.id DESC LIMIT 10 OFFSET ?", (guild_id, scope_id, row["token"], max(0, page) * 10))]
            return result

    def delete_user(self, user_id):
        with self.transaction() as db:
            rows = db.execute("SELECT guild_id,token FROM rating_players WHERE user_id=?", (user_id,)).fetchall()
            for row in rows:
                replacement = uuid.uuid4().hex
                db.execute("UPDATE rating_participants SET token=? WHERE token=? AND game_id IN (SELECT id FROM match_games WHERE guild_id=?)", (replacement, row["token"], row["guild_id"]))
                for table in ("rating_movements", "rating_profiles", "rating_movement_versions", "rating_checkpoints"):
                    db.execute(f"UPDATE {table} SET token=? WHERE guild_id=? AND token=?", (replacement, row["guild_id"], row["token"]))
            db.execute("DELETE FROM rating_players WHERE user_id=?", (user_id,))

    def affected_user_messages(self, user_id):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT DISTINCT m.guild_id,m.game_id FROM rating_result_messages m JOIN inhouse_reservations r ON r.guild_id=m.guild_id AND r.match_id=m.game_id JOIN inhouse_reservation_players p ON p.guild_id=r.guild_id AND p.reservation_id=r.id WHERE p.user_id=?", (user_id,))]
