import importlib.util
import random
import sys
import tempfile
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from test_queue_store import training, match, queue

ROOT = Path(__file__).resolve().parents[1] / "scrims_lol"
def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

math = load("rating_store_math", "rating_math.py")
rating = load("rating_store_test", "rating_store.py")


class RatingStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "test.db"
        self.training = training.TrainingStore(path)
        self.training.initialize()
        self.ratings = rating.RatingStore(path, math.RatingRules, math.rate_match)
        self.ratings.initialize()
        self.ratings.initialize()
        self.matches = match.MatchStore(path, self.ratings)
        self.queues = queue.QueueStore(path, match.MatchStore.create_inhouse_in_transaction, self.ratings)
        self.queues.initialize()
        self.q = self.queues.create_queue(1, "Ranked", 100)

    def create_game(self, timestamp=100, qid=None, guild=1, base=100):
        qid = qid or self.q
        for i in range(10):
            self.queues.join(guild, qid, base+i, queue.LANES[i % 5], now=timestamp+i)
        reservation = self.queues.reserve(guild, qid, now=timestamp+20)
        for i in range(10):
            outcome = self.queues.ready(guild, reservation, base+i, True, now=timestamp+21)
        return outcome["match_id"]

    def finish(self, game, winner="a", actor=100, opponent=101):
        # Team assignment is determined by the matcher; choose opponents from DB.
        with self.matches.transaction() as db:
            rows = db.execute("SELECT user_id,side FROM match_lineups WHERE game_id=?", (game,)).fetchall()
        a = next(r[0] for r in rows if r[1] == "a")
        b = next(r[0] for r in rows if r[1] == "b")
        report = self.matches.report(1, game, a, winner)
        self.matches.respond(1, game, b, report, True)
        return a, b, report

    def test_confirm_replay_and_void(self):
        first = self.create_game()
        self.assertEqual(self.ratings.leaderboard(1), [])
        a, b, report = self.finish(first)
        self.assertEqual(self.ratings.profile(1, a)["rating"], 1032)
        with self.matches.transaction() as db:
            lane = db.execute("SELECT lane FROM match_lineups WHERE game_id=? AND user_id=?", (first, a)).fetchone()[0]
        self.assertEqual(next(row for row in self.ratings.leaderboard(1) if row["user_id"] == a)["last_lane"], lane)
        self.matches.respond(1, first, b, report, True)
        self.assertEqual(self.ratings.profile(1, a)["games"], 1)
        second = self.create_game(200)
        self.finish(second, "b")
        old_history = self.matches.get_match(1, second)
        self.matches.staff_result(1, first, 999, "b", "correct")
        self.assertEqual(self.ratings.profile(1, a)["games"], 2)
        self.assertEqual(self.matches.get_match(1, second), old_history)
        self.matches.staff_void(1, first, 999, "void")
        self.assertEqual(self.ratings.profile(1, a)["games"], 1)

    def test_failure_rolls_back_result_and_rating(self):
        game = self.create_game()
        with self.matches.transaction() as db:
            players = db.execute("SELECT user_id,side FROM match_lineups WHERE game_id=?", (game,)).fetchall()
        a = next(p[0] for p in players if p[1] == "a")
        b = next(p[0] for p in players if p[1] == "b")
        report = self.matches.report(1, game, a, "a")
        with patch.object(self.ratings, "rate_match", side_effect=ValueError("failure")):
            with self.assertRaises(ValueError):
                self.matches.respond(1, game, b, report, True)
        self.assertEqual(self.matches.pending_result(1, game)["state"], "pending")
        self.assertEqual(self.ratings.leaderboard(1), [])

    def test_test_mode_and_existing_unsnapshotted_game_excluded(self):
        qid = self.queues.create_queue(1, "Test", 101, test_mode=True)
        game = self.create_game(qid=qid)
        self.finish(game)
        self.assertEqual(self.ratings.leaderboard(1), [])

    def test_scope_and_rule_snapshots_do_not_change(self):
        game = self.create_game()
        self.ratings.configure(1, 0, 1000, 32, 20, 10)
        a, _, _ = self.finish(game)
        self.assertEqual(self.ratings.profile(1, a)["rating"], 1032)
        other = self.queues.create_queue(1, "Separate", 102)
        self.ratings.set_queue_scope(1, other, True)
        later = self.create_game(200, other)
        self.finish(later)
        self.assertEqual(self.ratings.profile(1, a, 0)["games"], 1)
        self.assertEqual(self.ratings.profile(1, a, other)["games"], 1)

    def test_reservation_pins_scope_and_rules_before_ready(self):
        for i in range(10):
            self.queues.join(1, self.q, 100+i, queue.LANES[i % 5], now=i)
        reservation = self.queues.reserve(1, self.q, now=50)
        self.ratings.set_queue_scope(1, self.q, True)
        self.ratings.configure(1, 0, 1000, 32, 20, 10)
        for i in range(10):
            outcome = self.queues.ready(1, reservation, 100+i, True, now=51)
        a, _, _ = self.finish(outcome["match_id"])
        self.assertEqual(self.ratings.profile(1, a, 0)["rating"], 1032)
        self.assertIsNone(self.ratings.profile(1, a, self.q))

    def test_matchmaking_revalidates_rating_revision(self):
        for i in range(10):
            self.queues.join(1, self.q, 100+i, queue.LANES[i % 5], now=i)
        entered, resume = threading.Event(), threading.Event()
        original = queue.balance_teams
        def delayed(*args):
            entered.set()
            self.assertTrue(resume.wait(2))
            return original(*args)
        with patch.object(queue, "balance_teams", delayed), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.queues.reserve, 1, self.q, 50)
            self.assertTrue(entered.wait(2))
            self.ratings.configure(1, 0, 1000, 33, 64, 10)
            resume.set()
            with self.assertRaises(queue.QueueError):
                future.result(timeout=3)
        self.assertEqual(self.queues.pending(), [])

    def test_deleted_identity_is_not_restored_by_replay(self):
        first = self.create_game()
        a, _, _ = self.finish(first)
        self.ratings.set_result_message(1, first, 555, 777)
        self.assertEqual(self.ratings.affected_user_messages(a), [{"guild_id": 1, "game_id": first}])
        with self.ratings.transaction() as db:
            old_token = db.execute("SELECT token FROM rating_players WHERE guild_id=1 AND user_id=?", (a,)).fetchone()[0]
        self.training.delete_user(a)
        self.queues.delete_user(a)
        self.ratings.delete_user(a)
        with self.ratings.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM rating_participants WHERE token=?", (old_token,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM rating_movement_versions WHERE token=?", (old_token,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM rating_checkpoints WHERE token=?", (old_token,)).fetchone()[0], 0)
        self.matches.staff_result(1, first, 999, "b", "correct")
        self.assertIsNone(self.ratings.profile(1, a))
        self.assertNotIn(a, [x["user_id"] for x in self.ratings.leaderboard(1)])

    def test_unrated_old_game_remains_unrated(self):
        lineup = [{"user_id": 200+i, "side": "a" if i < 5 else "b", "lane": queue.LANES[i % 5]} for i in range(10)]
        game = self.matches.create_inhouse(1, lineup)
        report = self.matches.report(1, game, 200, "a")
        self.matches.respond(1, game, 205, report, True)
        self.assertEqual(self.ratings.leaderboard(1), [])

    def test_existing_matches_are_not_rated_on_activation_or_correction(self):
        path = Path(self.tmp.name) / "old.db"
        training.TrainingStore(path).initialize()
        old = match.MatchStore(path)
        lineup = [{"user_id": 200+i, "side": "a" if i < 5 else "b", "lane": queue.LANES[i % 5]} for i in range(10)]
        game = old.create_inhouse(1, lineup, now=10)
        report = old.report(1, game, 200, "a")
        old.respond(1, game, 205, report, True)
        new_ratings = rating.RatingStore(path, math.RatingRules, math.rate_match)
        new_ratings.initialize()
        match.MatchStore(path, new_ratings).staff_result(1, game, 999, "b", "correction")
        self.assertEqual(new_ratings.leaderboard(1), [])

    def test_balance_improves_equal_preference_teams_and_keeps_duo(self):
        entries = [dict(user_id=i, joined_at=i, primary_lane=None, secondary_lane=None, fill=True, duo_id=None) for i in range(10)]
        entries[0]["duo_id"], entries[1]["duo_id"] = 1, 0
        # Discord user IDs are positive; use another pair for the duo.
        entries[0]["duo_id"] = entries[1]["duo_id"] = None
        entries[2]["duo_id"], entries[3]["duo_id"] = 3, 2
        lineup = queue.build_teams(entries)
        ratings = {i: 1200 if i < 5 else 800 for i in range(10)}
        result = queue.balance_teams(lineup, entries, ratings)
        sides = {p["user_id"]: p["side"] for p in result}
        self.assertEqual(sides[2], sides[3])
        self.assertLessEqual(abs(sum(ratings[u] for u in sides if sides[u] == "a") - sum(ratings[u] for u in sides if sides[u] == "b")), 400)

    def test_void_old_game_recalculates_placement_for_later_game(self):
        games = []
        for i in range(11):
            game = self.create_game(100 + i * 100)
            self.finish(game, "a" if i % 2 == 0 else "b")
            games.append(game)
        before = next(x for x in self.ratings.game_movements(1, games[-1]) if x["user_id"] == 100)
        lineup_before = self.matches.get_match(1, games[-1])
        with self.matches.transaction() as db:
            roster_before = [tuple(row) for row in db.execute("SELECT side,lane,user_id FROM match_lineups WHERE game_id=? ORDER BY side,lane", (games[-1],))]
        self.matches.staff_void(1, games[0], 999, "correction")
        after = next(x for x in self.ratings.game_movements(1, games[-1]) if x["user_id"] == 100)
        self.assertNotEqual(before["delta"], after["delta"])
        self.assertEqual(self.ratings.profile(1, 100)["games"], 10)
        self.assertEqual(self.matches.get_match(1, games[-1]), lineup_before)
        with self.matches.transaction() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT side,lane,user_id FROM match_lineups WHERE game_id=? ORDER BY side,lane", (games[-1],))], roster_before)

    def test_board_pagination_and_guild_isolation(self):
        game = self.create_game()
        self.finish(game)
        self.ratings.set_board(1, 100, 200, 0)
        self.assertEqual(self.ratings.board(1, 200, 1)["page"], 0)
        with self.assertRaises(ValueError):
            self.ratings.board(2, 200)
        self.assertEqual(self.ratings.leaderboard(2), [])
        with self.ratings.transaction() as db:
            for i in range(20):
                token = f"synthetic-{i}"
                db.execute("INSERT INTO rating_players VALUES(?,?,?)", (1, 1000+i, token))
                db.execute("INSERT INTO rating_profiles VALUES(?,?,?,?,?,?,?,?)", (1, 0, token, 1000+i, 1, 1, 0, 1))
        self.assertEqual(self.ratings.board(1, 200, 1)["page"], 1)
        self.assertEqual(len(self.ratings.leaderboard(1, 0, 10, 10)), 10)
        self.assertEqual(self.ratings.board(1, 200, 99)["page"], 2)
        self.ratings.remove_board(1, 200)
        with self.assertRaises(ValueError):
            self.ratings.board(1, 200)

    def test_concurrent_duplicate_confirmations_apply_rating_once(self):
        game = self.create_game()
        with self.matches.transaction() as db:
            rows = db.execute("SELECT user_id,side FROM match_lineups WHERE game_id=?", (game,)).fetchall()
        a = next(r[0] for r in rows if r[1] == "a")
        b = next(r[0] for r in rows if r[1] == "b")
        report = self.matches.report(1, game, a, "a")
        def confirm(_):
            return self.matches.respond(1, game, b, report, True, "same-confirmation")
        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(confirm, range(2)))
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(self.ratings.profile(1, a)["games"], 1)
        self.assertEqual(len(self.ratings.game_movements(1, game)), 10)
        with self.ratings.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM rating_movement_versions WHERE game_id=?", (game,)).fetchone()[0], 10)
        self.matches.staff_result(1, game, 999, "b", "correct")
        with self.ratings.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM rating_movement_versions WHERE game_id=?", (game,)).fetchone()[0], 20)

    def test_matchmaking_rejects_recalculated_rating_snapshot(self):
        first = self.create_game()
        self.finish(first)
        for i in range(10):
            self.queues.join(1, self.q, 100+i, queue.LANES[i % 5], now=300+i)
        entered, resume = threading.Event(), threading.Event()
        original = queue.balance_teams
        def delayed(*args):
            entered.set()
            self.assertTrue(resume.wait(2))
            return original(*args)
        with patch.object(queue, "balance_teams", delayed), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.queues.reserve, 1, self.q, 350)
            self.assertTrue(entered.wait(2))
            self.matches.staff_result(1, first, 999, "b", "correct")
            resume.set()
            with self.assertRaises(queue.QueueError):
                future.result(timeout=3)
        self.assertEqual(self.queues.pending(), [])

    def test_small_rating_difference_keeps_primary_positions(self):
        entries = [dict(user_id=i + 1, joined_at=i, primary_lane=queue.LANES[i % 5], secondary_lane=None, fill=True, duo_id=None) for i in range(10)]
        lineup = queue.build_teams(entries)
        ratings = {i + 1: 1000 + (10 if i < 5 else 0) for i in range(10)}
        result = queue.balance_teams(lineup, entries, ratings)
        primary = {p["user_id"]: p["primary_lane"] for p in entries}
        self.assertTrue(all(player["lane"] == primary[player["user_id"]] for player in result))

    def test_versioned_migration_from_v1_is_idempotent(self):
        game = self.create_game()
        self.finish(game)
        with self.ratings.transaction() as db:
            db.execute("DROP TABLE rating_dirty_messages")
            db.execute("DROP TABLE rating_checkpoints")
            db.execute("DROP INDEX rating_games_scope")
            db.execute("DROP INDEX match_games_chrono")
            db.execute("DROP TABLE rating_movement_versions")
            db.execute("DROP TABLE rating_result_messages")
            db.execute("DROP TABLE rating_boards")
            db.execute("UPDATE rating_schema SET version=1")
        self.ratings.initialize()
        self.ratings.initialize()
        self.assertEqual(len(self.ratings.game_movements(1, game)), 10)
        with self.ratings.transaction() as db:
            self.assertEqual(db.execute("SELECT version FROM rating_schema").fetchone()[0], 6)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_profile_stats_and_history_are_guild_scoped(self):
        game = self.create_game()
        a, b, _ = self.finish(game, "a")
        winner = self.ratings.profile(1, a)
        loser = self.ratings.profile(1, b)
        self.assertEqual((winner["games"], winner["wins"], winner["losses"], winner["streak"]), (1, 1, 0, 1))
        self.assertEqual((loser["games"], loser["wins"], loser["losses"], loser["streak"]), (1, 0, 1, -1))
        self.assertEqual(winner["history"][0]["game_id"], game)
        self.assertIsNone(self.ratings.profile(2, a))
        self.assertEqual(self.ratings.profile(1, a, 0, 1)["history"], [])

    def test_incremental_replay_equals_full_repair_with_overlapping_rosters(self):
        games = []
        for i in range(6):
            game = self.create_game(100 + i * 100, base=100 + (i % 3) * 5)
            self.finish(game, "a" if i % 2 else "b")
            games.append(game)
        self.matches.staff_result(1, games[1], 999, "b", "correct")
        self.matches.staff_void(1, games[3], 999, "void")
        copy_path = Path(self.tmp.name) / "full.db"
        with closing(sqlite3.connect(str(self.ratings.path))) as source, closing(sqlite3.connect(str(copy_path))) as target:
            source.backup(target)
        full = rating.RatingStore(copy_path, math.RatingRules, math.rate_match)
        full.repair_scope(1, 0)
        for table, columns in (("rating_profiles", "guild_id,scope_id,token,rating,games,wins,losses,streak"),
                               ("rating_movements", "guild_id,scope_id,game_id,token,side,before,delta,after"),
                               ("rating_checkpoints", "guild_id,scope_id,token,played_at,game_id,rating,games,wins,losses,streak")):
            with self.ratings.transaction() as actual, full.transaction() as expected:
                sql = f"SELECT {columns} FROM {table} ORDER BY 1,2,3,4,5"
                self.assertEqual([tuple(r) for r in actual.execute(sql)], [tuple(r) for r in expected.execute(sql)], table)

    def test_only_changed_result_messages_are_marked_for_refresh(self):
        first = self.create_game(100, base=100)
        self.finish(first, "a")
        later = self.create_game(200, base=200)
        self.finish(later, "a")
        self.ratings.set_result_message(1, first, 1, 101)
        self.ratings.set_result_message(1, later, 1, 102)
        self.matches.staff_result(1, first, 999, "b", "correct")
        revision = self.ratings.dirty_result(1, first)
        self.assertIsNotNone(revision)
        self.assertEqual(self.ratings.scope_result_messages(1, first), [])
        self.matches.staff_result(1, first, 999, "a", "correct again")
        self.ratings.acknowledge_result(1, first, revision)
        self.assertNotEqual(self.ratings.dirty_result(1, first), None)

    def test_correction_marks_later_changed_message(self):
        first = self.create_game(100)
        self.finish(first, "a")
        later = self.create_game(200)
        self.finish(later, "a")
        self.ratings.set_result_message(1, later, 1, 102)
        self.matches.staff_result(1, first, 999, "b", "correct")
        self.assertEqual([row["game_id"] for row in self.ratings.scope_result_messages(1, first)], [later])

    def test_verify_copy_detects_corruption_and_repair_restores(self):
        game = self.create_game()
        self.finish(game)
        self.assertTrue(self.ratings.verify_scope(1, 0))
        with self.ratings.transaction() as db:
            db.execute("UPDATE rating_profiles SET rating=rating+123 WHERE guild_id=1 AND scope_id=0")
        self.assertFalse(self.ratings.verify_scope(1, 0))
        self.ratings.repair_scope(1, 0)
        self.assertTrue(self.ratings.verify_scope(1, 0))

    def test_seeded_corrections_and_voids_match_full_replay(self):
        rng = random.Random(2026)
        ids = []
        with self.ratings.transaction() as db:
            for index in range(30):
                users = rng.sample(range(100, 125), 10)
                lineup = [{"user_id": uid, "side": "a" if n < 5 else "b", "lane": queue.LANES[n % 5]} for n, uid in enumerate(users)]
                game_id = db.execute("INSERT INTO match_games(guild_id,number,status,blue_side,created_at,mode,is_test,result_state,winner) VALUES(1,1,'finished','a',?,'inhouse',0,'confirmed',?)", (index // 2, rng.choice(("a", "b")))).lastrowid
                self.ratings.snapshot(db, 1, self.q, game_id, lineup, False)
                ids.append(game_id)
            self.ratings.rebuild_full(db, 1, ids[0])
        for index in (0, 7, 15, 29):
            self.matches.staff_result(1, ids[index], 999, "b", f"correct {index}")
            self.assertTrue(self.ratings.verify_scope(1, 0))
        self.matches.staff_void(1, ids[10], 999, "void")
        self.assertTrue(self.ratings.verify_scope(1, 0))
