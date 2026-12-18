"""Shared, transactional match and result operations."""

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


class MatchError(ValueError):
    pass


class MatchStore:
    def __init__(self, path, ratings=None):
        self.path = Path(path)
        self.ratings = ratings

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

    @staticmethod
    def _game(db, guild_id, game_id):
        game = db.execute("SELECT * FROM match_games WHERE guild_id=? AND id=?", (guild_id, game_id)).fetchone()
        if not game:
            raise MatchError("Game not found")
        return game

    @staticmethod
    def _side(db, game, actor):
        row = db.execute("SELECT side FROM match_lineups WHERE game_id=? AND user_id=?", (game["id"], actor)).fetchone()
        if row:
            return row[0]
        raise MatchError("Only match participants may report results")

    @classmethod
    def _can_manage(cls, db, game, actor):
        try:
            cls._side(db, game, actor)
            return
        except MatchError:
            if game["mode"] == "scrim" and game["encounter_id"]:
                row = db.execute("SELECT captain_a,captain_b FROM training_encounters WHERE guild_id=? AND id=?", (game["guild_id"], game["encounter_id"])).fetchone()
                if row and actor is not None and actor in row:
                    return
            raise

    @staticmethod
    def _lookup_request(db, guild_id, key):
        return db.execute("SELECT r.* FROM match_request_aliases a JOIN match_results r ON r.id=a.event_id WHERE a.guild_id=? AND a.request_key=?", (guild_id, key)).fetchone() if key else None

    @staticmethod
    def _bind_request(db, guild_id, key, event_id):
        if key:
            previous = db.execute("SELECT event_id FROM match_request_aliases WHERE guild_id=? AND request_key=?", (guild_id, key)).fetchone()
            if previous and previous[0] != event_id:
                raise MatchError("Idempotency key already used")
            if not previous:
                db.execute("INSERT INTO match_request_aliases(guild_id,request_key,event_id) VALUES(?,?,?)", (guild_id, key, event_id))

    @staticmethod
    def _event(db, guild_id, game_id, actor, action, old, new, reason, now, key=None, related_report_id=None):
        if key:
            previous = MatchStore._lookup_request(db, guild_id, key)
            if previous:
                if (previous["game_id"], previous["actor_id"], previous["action"], previous["new_winner"], previous["reason"], previous["related_report_id"]) != (game_id, actor, action, new, reason, related_report_id):
                    raise MatchError("Idempotency key already used")
                return previous["id"], True
        cursor = db.execute("INSERT INTO match_results(guild_id,game_id,actor_id,old_winner,new_winner,reason,created_at,action,request_key,related_report_id) VALUES(?,?,?,?,?,?,?,?,?,?)", (guild_id, game_id, actor, old, new, reason, now, action, key, related_report_id))
        MatchStore._bind_request(db, guild_id, key, cursor.lastrowid)
        return cursor.lastrowid, False

    @staticmethod
    def _admin_event(db, guild_id, game_id, actor, action, details, now):
        db.execute("INSERT INTO match_admin_actions(guild_id,game_id,actor_id,action,details,created_at) VALUES(?,?,?,?,?,?)", (guild_id, game_id, actor, action, json.dumps(details, ensure_ascii=False), now))

    def create_inhouse(self, guild_id, lineup, now=None, request_key=None, test_mode=False):
        """Create a standalone match; matchmaking is deliberately outside this store."""
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            return self.create_inhouse_in_transaction(db, guild_id, lineup, now, request_key, test_mode)

    @staticmethod
    def create_inhouse_in_transaction(db, guild_id, lineup, now, request_key=None, test_mode=False, reservation_id=None):
        if len(lineup) != 10 or any(not isinstance(p.get("user_id"), int) or p["user_id"] <= 0 for p in lineup) or len({p["user_id"] for p in lineup}) != 10:
            raise MatchError("Both lineups must have five distinct players")
        if {p["side"] for p in lineup} != {"a", "b"} or any(sum(p["side"] == side for p in lineup) != 5 for side in ("a", "b")):
            raise MatchError("Both lineups must have five distinct players")
        canonical = json.dumps(sorted((p["side"], p["lane"], p["user_id"]) for p in lineup), ensure_ascii=False, separators=(",", ":"))
        if request_key:
            previous = db.execute("SELECT r.game_id,r.payload,g.is_test FROM match_create_requests r JOIN match_games g ON g.id=r.game_id WHERE r.guild_id=? AND r.request_key=?", (guild_id, request_key)).fetchone()
            if previous:
                if previous["payload"] != '[]' and (previous["payload"] != canonical or previous["is_test"] != int(test_mode)):
                    raise MatchError("Idempotency key already used")
                return previous["game_id"]
        has_reservations = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='inhouse_active_players'").fetchone()
        for player in lineup:
            if db.execute("SELECT 1 FROM match_lineups l JOIN match_games g ON g.id=l.game_id WHERE g.guild_id=? AND g.mode='inhouse' AND g.status='playing' AND l.user_id=?", (guild_id, player["user_id"])).fetchone():
                raise MatchError("A player is already in an active inhouse")
            if has_reservations:
                active = db.execute("SELECT a.reservation_id,r.status,g.status AS game_status FROM inhouse_active_players a JOIN inhouse_reservations r ON r.id=a.reservation_id LEFT JOIN match_games g ON g.id=r.match_id WHERE a.guild_id=? AND a.user_id=?", (guild_id, player["user_id"])).fetchone()
                if active and active["reservation_id"] != reservation_id and (active["status"] == "ready" or active["game_status"] == "playing"):
                    raise MatchError("A player is already in an active inhouse")
        game_id = db.execute("INSERT INTO match_games(guild_id,encounter_id,number,status,blue_side,created_at,mode,is_test) VALUES(?,NULL,1,'playing','a',?,'inhouse',?)", (guild_id, now, int(test_mode))).lastrowid
        try:
            for p in lineup:
                db.execute("INSERT INTO match_lineups(game_id,side,lane,user_id) VALUES(?,?,?,?)", (game_id, p["side"], p["lane"], p["user_id"]))
        except sqlite3.IntegrityError as exc:
            raise MatchError("Invalid lineup") from exc
        if request_key:
            db.execute("INSERT INTO match_create_requests(guild_id,request_key,game_id,payload) VALUES(?,?,?,?)", (guild_id, request_key, game_id, canonical))
        return game_id

    def report(self, guild_id, game_id, actor, winner, request_key=None, now=None, *, expected_revision=None):
        now = int(time.time()) if now is None else int(now)
        if winner not in ("a", "b"):
            raise MatchError("Invalid winner")
        with self.transaction() as db:
            game = self._game(db, guild_id, game_id)
            if expected_revision is not None:
                revision = db.execute("SELECT COALESCE(MAX(id),0) FROM match_results WHERE guild_id=? AND game_id=?", (guild_id, game_id)).fetchone()[0]
                if revision != expected_revision:
                    raise MatchError("Match result changed while processing")
            side = self._side(db, game, actor)
            if request_key:
                event = self._lookup_request(db, guild_id, request_key)
                if event:
                    if (event["game_id"], event["actor_id"], event["action"], event["new_winner"]) != (game_id, actor, "report", winner):
                        raise MatchError("Idempotency key already used")
                    return event["id"]
            if game["status"] == "playing" and game["result_state"] == "pending" and game["proposed_by"] == actor and game["proposed_winner"] == winner:
                existing = db.execute("SELECT id FROM match_results WHERE guild_id=? AND game_id=? AND action='report' ORDER BY id DESC LIMIT 1", (guild_id, game_id)).fetchone()
                self._bind_request(db, guild_id, request_key, existing[0])
                return existing[0]
            if game["status"] != "playing" or game["result_state"] != "none":
                raise MatchError("A result is already pending or finished")
            report_id, _ = self._event(db, guild_id, game_id, actor, "report", None, winner, "", now, request_key)
            db.execute("UPDATE match_games SET result_state='pending',proposed_winner=?,proposed_by=?,proposed_side=? WHERE guild_id=? AND id=?", (winner, actor, side, guild_id, game_id))
            return report_id

    def respond(self, guild_id, game_id, actor, report_id, accept, request_key=None, now=None):
        now = int(time.time()) if now is None else int(now)
        action = "confirm" if accept else "dispute"
        with self.transaction() as db:
            game = self._game(db, guild_id, game_id)
            if request_key:
                event = self._lookup_request(db, guild_id, request_key)
                if event:
                    if (event["game_id"], event["actor_id"], event["action"], event["related_report_id"]) != (game_id, actor, action, report_id):
                        raise MatchError("Idempotency key already used")
                    return event["id"]
            side = self._side(db, game, actor)
            repeated = db.execute("SELECT id FROM match_results WHERE guild_id=? AND game_id=? AND actor_id=? AND action=? AND related_report_id=?", (guild_id, game_id, actor, action, report_id)).fetchone()
            if repeated:
                self._bind_request(db, guild_id, request_key, repeated[0])
                return repeated[0]
            latest = db.execute("SELECT id FROM match_results WHERE guild_id=? AND game_id=? AND action='report' ORDER BY id DESC LIMIT 1", (guild_id, game_id)).fetchone()
            if game["status"] != "playing" or game["result_state"] != "pending" or not latest or latest[0] != report_id:
                raise MatchError("This result proposal is no longer active")
            if side == game["proposed_side"]:
                raise MatchError("Only the opposing side can confirm or dispute")
            event_id, _ = self._event(db, guild_id, game_id, actor, action, None, game["proposed_winner"], "", now, request_key, report_id)
            if accept:
                db.execute("UPDATE match_games SET status='finished',result_state='confirmed',winner=proposed_winner,result_actor=?,result_at=? WHERE guild_id=? AND id=?", (actor, now, guild_id, game_id))
                if self.ratings:
                    self.ratings.rebuild(db, guild_id, game_id)
                if game["encounter_id"]:
                    db.execute("UPDATE training_encounters SET last_activity=? WHERE guild_id=? AND id=?", (now, guild_id, game["encounter_id"]))
            else:
                db.execute("UPDATE match_games SET result_state='disputed' WHERE guild_id=? AND id=?", (guild_id, game_id))
            return event_id

    def staff_result(self, guild_id, game_id, actor, winner, reason, request_key=None, now=None):
        now = int(time.time()) if now is None else int(now)
        if winner not in ("a", "b") or not reason.strip():
            raise MatchError("Winner and reason are required")
        with self.transaction() as db:
            game = self._game(db, guild_id, game_id)
            last = db.execute("SELECT * FROM match_results WHERE guild_id=? AND game_id=? ORDER BY id DESC LIMIT 1", (guild_id, game_id)).fetchone()
            if last and game["status"] == "finished" and (last["action"], last["actor_id"], last["new_winner"], last["reason"]) == ("staff_result", actor, winner, reason):
                self._bind_request(db, guild_id, request_key, last["id"])
                return last["id"]
            event_id, repeated = self._event(db, guild_id, game_id, actor, "staff_result", game["winner"], winner, reason, now, request_key)
            if repeated:
                return event_id
            if game["status"] not in ("playing", "finished"):
                raise MatchError("Game is not available for a result")
            db.execute("UPDATE match_games SET status='finished',result_state='confirmed',winner=?,result_actor=?,result_at=? WHERE guild_id=? AND id=?", (winner, actor, now, guild_id, game_id))
            if self.ratings:
                self.ratings.rebuild(db, guild_id, game_id)
            if game["encounter_id"]:
                db.execute("UPDATE training_encounters SET last_activity=? WHERE guild_id=? AND id=?", (now, guild_id, game["encounter_id"]))
            self._admin_event(db, guild_id, game_id, actor, "staff_result", {"old": game["winner"], "new": winner, "reason": reason}, now)
            return event_id

    def staff_void(self, guild_id, game_id, actor, reason, request_key=None, now=None):
        now = int(time.time()) if now is None else int(now)
        if not reason.strip():
            raise MatchError("A cancellation reason is required")
        with self.transaction() as db:
            game = self._game(db, guild_id, game_id)
            last = db.execute("SELECT * FROM match_results WHERE guild_id=? AND game_id=? ORDER BY id DESC LIMIT 1", (guild_id, game_id)).fetchone()
            if last and game["status"] == "void" and (last["action"], last["actor_id"], last["reason"]) == ("staff_void", actor, reason):
                self._bind_request(db, guild_id, request_key, last["id"])
                return last["id"]
            event_id, repeated = self._event(db, guild_id, game_id, actor, "staff_void", game["winner"], "", reason, now, request_key)
            if repeated:
                return event_id
            if game["status"] not in ("playing", "finished"):
                raise MatchError("Game cannot be cancelled")
            db.execute("UPDATE match_games SET status='void',result_state='void',winner=NULL,result_actor=?,result_at=?,void_reason=? WHERE guild_id=? AND id=?", (actor, now, reason, guild_id, game_id))
            if self.ratings:
                self.ratings.rebuild(db, guild_id, game_id)
            if game["encounter_id"]:
                db.execute("UPDATE training_encounters SET last_activity=? WHERE guild_id=? AND id=?", (now, guild_id, game["encounter_id"]))
            self._admin_event(db, guild_id, game_id, actor, "staff_void", {"old": game["winner"], "reason": reason}, now)
            return event_id

    def player_history(self, guild_id, user_id, mode=None):
        if mode not in (None, "scrim", "inhouse"):
            raise MatchError("Invalid match mode")
        with self.transaction() as db:
            sql = "SELECT g.id,g.mode,g.status,g.winner,g.result_state,g.created_at,g.duration_seconds,l.side,l.lane,s.stats AS player_stats FROM match_games g JOIN match_lineups l ON l.game_id=g.id LEFT JOIN match_stats s ON s.game_id=g.id AND s.side=l.side AND s.lane=l.lane WHERE g.guild_id=? AND l.user_id=? AND g.is_test=0"
            params = [guild_id, user_id]
            if mode:
                sql += " AND g.mode=?"
                params.append(mode)
            result = [dict(row) for row in db.execute(sql + " ORDER BY g.created_at DESC,g.id DESC", params)]
            for entry in result:
                entry["player_stats"] = json.loads(entry["player_stats"]) if entry["player_stats"] else None
            return result

    def result_history(self, guild_id, game_id):
        with self.transaction() as db:
            self._game(db, guild_id, game_id)
            return [dict(row) for row in db.execute("SELECT * FROM match_results WHERE guild_id=? AND game_id=? ORDER BY id", (guild_id, game_id))]

    def player_stats_summary(self, guild_id, user_id, mode=None):
        summary = {"games_with_kda": 0, "kills": 0, "deaths": 0, "assists": 0, "cs_games": 0, "cs": 0, "gold_games": 0, "gold": 0}
        for row in self.player_history(guild_id, user_id, mode):
            if row["status"] == "void" or not isinstance(row["player_stats"], dict):
                continue
            stats = row["player_stats"]
            if all(isinstance(stats.get(key), int) and not isinstance(stats[key], bool) and stats[key] >= 0 for key in ("kills", "deaths", "assists")):
                summary["games_with_kda"] += 1
                for key in ("kills", "deaths", "assists"):
                    summary[key] += stats[key]
            for key in ("cs", "gold"):
                if isinstance(stats.get(key), int) and not isinstance(stats[key], bool) and stats[key] >= 0:
                    summary[key + "_games"] += 1
                    summary[key] += stats[key]
        return summary

    def get_match(self, guild_id, game_id):
        with self.transaction() as db:
            return dict(self._game(db, guild_id, game_id))

    def recent_matches(self, guild_id, limit=30):
        with self.transaction() as db:
            return [dict(row) for row in db.execute("SELECT id,mode,status,result_state,winner,created_at,is_test FROM match_games WHERE guild_id=? ORDER BY created_at DESC,id DESC LIMIT ?", (guild_id, max(1, min(int(limit), 100))))]

    def active_count(self, guild_id):
        with self.transaction() as db:
            return db.execute("SELECT COUNT(*) FROM match_games WHERE guild_id=? AND status IN ('preparing','playing')", (guild_id,)).fetchone()[0]

    def admin_history(self, guild_id, game_id):
        with self.transaction() as db:
            self._game(db, guild_id, game_id)
            return [dict(row) for row in db.execute("SELECT * FROM match_admin_actions WHERE guild_id=? AND game_id=? ORDER BY id", (guild_id, game_id))]

    def pending_result(self, guild_id, game_id):
        with self.transaction() as db:
            game = self._game(db, guild_id, game_id)
            if game["result_state"] not in ("pending", "disputed"):
                return None
            row = db.execute("SELECT id FROM match_results WHERE guild_id=? AND game_id=? AND action='report' ORDER BY id DESC LIMIT 1", (guild_id, game_id)).fetchone()
            return {"report_id": row[0], "state": game["result_state"], "winner": game["proposed_winner"]} if row else None

    def set_stats(self, guild_id, game_id, actor, side, lane, stats, staff=False):
        if side not in ("a", "b") or lane not in ("top", "jungle", "mid", "adc", "support") or not isinstance(stats, dict):
            raise MatchError("Invalid statistics")
        with self.transaction() as db:
            game = self._game(db, guild_id, game_id)
            if game["status"] not in ("playing", "finished"):
                raise MatchError("Statistics require a started game")
            if not staff:
                self._can_manage(db, game, actor)
            if not db.execute("SELECT 1 FROM match_lineups WHERE game_id=? AND side=? AND lane=?", (game_id, side, lane)).fetchone():
                raise MatchError("Lineup slot not found")
            old = db.execute("SELECT stats FROM match_stats WHERE game_id=? AND side=? AND lane=?", (game_id, side, lane)).fetchone()
            db.execute("INSERT INTO match_stats(game_id,side,lane,stats) VALUES(?,?,?,?) ON CONFLICT(game_id,side,lane) DO UPDATE SET stats=excluded.stats", (game_id, side, lane, json.dumps(stats, ensure_ascii=False)))
            if staff:
                self._admin_event(db, guild_id, game_id, actor, "stats_update", {"side": side, "lane": lane, "old": json.loads(old[0]) if old else None, "new": stats}, int(time.time()))

    def add_photo(self, guild_id, game_id, actor, channel_id, message_id, url, staff=False, now=None):
        now = int(time.time()) if now is None else int(now)
        with self.transaction() as db:
            game = self._game(db, guild_id, game_id)
            if not staff:
                self._can_manage(db, game, actor)
            existing = db.execute("SELECT * FROM match_photos WHERE guild_id=? AND channel_id=? AND message_id=?", (guild_id, channel_id, message_id)).fetchone()
            if existing:
                if (existing["game_id"], existing["actor_id"], existing["url"]) != (game_id, actor, url):
                    raise MatchError("Screenshot message already used")
                return existing["id"]
            return db.execute("INSERT INTO match_photos(guild_id,game_id,actor_id,channel_id,message_id,url,created_at) VALUES(?,?,?,?,?,?,?)", (guild_id, game_id, actor, channel_id, message_id, url, now)).lastrowid
