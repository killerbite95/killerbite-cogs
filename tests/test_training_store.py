import importlib.util
import json
import tempfile
import unittest
import sqlite3
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

spec = importlib.util.spec_from_file_location("training_store_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "training_store.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
match_spec = importlib.util.spec_from_file_location("match_store_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "match_store.py")
match_module = importlib.util.module_from_spec(match_spec)
match_spec.loader.exec_module(match_module)


class TrainingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = module.TrainingStore(Path(self.tmp.name) / "test.db")
        self.store.initialize()
        self.matches = match_module.MatchStore(self.store.path)
        self.post = self.store.create_post(1, 101, 42, 1000, {"description": "practice"}, now=100)
        self.encounter = self.store.match(1, self.post, 102, now=101)

    def result(self, guild_id, game_id, actor, winner, reason="", staff=False, now=None):
        if staff:
            return self.matches.staff_result(guild_id, game_id, actor, winner, reason, now=now)
        game = next(game for game in self.store.history(guild_id, self.encounter) if game["id"] == game_id)
        side = "a" if actor == 101 else "b"
        actor_id = next(slot["user_id"] for slot in game["lineups"] if slot["side"] == side)
        opposite = next(slot["user_id"] for slot in game["lineups"] if slot["side"] != side)
        report = self.matches.report(guild_id, game_id, actor_id, winner, now=now)
        return self.matches.respond(guild_id, game_id, opposite, report, True, now=now)

    def game(self, number_offset=0):
        existing = self.store.history(1, self.encounter)
        game = existing[-1]["id"] if existing and existing[-1]["status"] == "preparing" else self.store.prepare_game(1, self.encounter, 101, blue_side="b", now=200)
        for side, captain, base in (("a", 101, 1000), ("b", 102, 2000)):
            for index, lane in enumerate(module.LANES):
                self.store.set_slot(1, game, captain, side, lane, base + index + number_offset)
        self.store.start_game(1, game, 101)
        self.store.start_game(1, game, 102)
        return game

    def test_scrim_preferences_are_persisted_without_reinterpreting_games(self):
        details = {"side": "open", "looks_for": "open", "tier_min": "Diamante", "tier_max": "Master", "fearless": True}
        post = self.store.create_post(1, 200, 42, 1000, details, now=100)
        self.store.initialize()
        self.assertEqual(json.loads(self.store.get_post(1, post)["details"]), details)
        self.assertEqual(self.store.history(1, self.encounter), [])

    def test_two_games_have_independent_lineups_results_and_photos(self):
        first = self.game()
        self.result(1, first, 101, "a", now=300)
        self.matches.add_photo(1, first, 101, 4, 5, "https://example.test/1", now=301)
        proposal = self.store.propose(1, self.encounter, 101, 500, now=310)
        self.assertEqual(self.store.respond(1, proposal, 102, True, now=311), "accepted")
        second = self.game(number_offset=20)
        self.result(1, second, 102, "b", now=400)
        games = self.store.history(1, self.encounter)
        self.assertEqual([x["winner"] for x in games], ["a", "b"])
        self.assertNotEqual(games[0]["lineups"], games[1]["lineups"])
        self.assertEqual([len(x["photos"]) for x in games], [1, 0])

    def test_declining_or_expiring_never_creates_another_game(self):
        first = self.game()
        self.result(1, first, 101, "a", now=300)
        proposal = self.store.propose(1, self.encounter, 101, 400, now=301)
        self.assertEqual(self.store.respond(1, proposal, 102, False, now=302), "declined")
        with self.assertRaises(module.TrainingError):
            self.store.prepare_game(1, self.encounter, 101, now=303)
        proposal = self.store.propose(1, self.encounter, 102, 400, now=304)
        self.store.expire(now=401)
        with self.assertRaises(module.TrainingError):
            self.store.respond(1, proposal, 101, True, now=401)
        self.assertEqual(len(self.store.history(1, self.encounter)), 1)

    def test_results_can_be_corrected_without_changing_other_games(self):
        first = self.game()
        self.result(1, first, 101, "a", now=300)
        with self.assertRaises(match_module.MatchError):
            self.result(1, first, 101, "b", reason="fix", now=301)
        self.result(1, first, 999, "b", reason="correction", staff=True, now=302)
        self.assertEqual(self.store.history(1, self.encounter)[0]["winner"], "b")
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT old_winner,new_winner FROM match_results WHERE action='staff_result' ORDER BY id").fetchall()[0][:], ("a", "b"))

    def test_guild_isolation_and_duplicate_players(self):
        game = self.store.prepare_game(1, self.encounter, 101, now=200)
        self.store.set_slot(1, game, 101, "a", "top", 5)
        with self.assertRaises(module.TrainingError):
            self.store.set_slot(1, game, 102, "b", "top", 5)
        with self.assertRaises(module.TrainingError):
            self.store.history(2, self.encounter)
        with self.assertRaises(module.TrainingError):
            self.store.start_game(1, game, 101)

    def test_move_player_between_positions_before_start(self):
        game = self.store.prepare_game(1, self.encounter, 101, now=200)
        self.store.set_slot(1, game, 101, "a", "top", 5)
        self.store.set_slot(1, game, 101, "a", "mid", 5)
        self.assertEqual(self.store.history(1, self.encounter)[0]["lineups"], [{"side": "a", "lane": "mid", "user_id": 5}])

    def test_simultaneous_match_has_only_one_winner(self):
        post = self.store.create_post(1, 1, 10, 1000, {}, now=1)
        def claim(user):
            try:
                self.store.match(1, post, user, now=2)
                return True
            except module.TrainingError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(claim, (2, 3))), [True, False])

    def test_public_signups_copy_only_to_first_lineup(self):
        post = self.store.create_post(1, 200, 42, 1000, {"side": "mix", "looks_for": "open"}, now=100)
        self.store.signup(1, post, 201, "a", "top", now=101)
        with self.assertRaises(module.TrainingError):
            self.store.signup(1, post, 202, "a", "top", now=101)
        self.store.signup(1, post, 202, "b", "mid", now=101)
        encounter = self.store.match(1, post, 203, now=102)
        game = self.store.prepare_game(1, encounter, 200, now=103)
        lineups = self.store.history(1, encounter)[0]["lineups"]
        self.assertCountEqual([(x["side"], x["lane"], x["user_id"]) for x in lineups], [("a", "top", 201), ("b", "mid", 202)])
        with self.assertRaises(module.TrainingError):
            self.store.leave_post(1, post, 201)

    def test_team_sides_do_not_accept_public_signups(self):
        post = self.store.create_post(1, 200, 42, 1000, {"side": "team", "looks_for": "open"}, now=100)
        with self.assertRaises(module.TrainingError):
            self.store.signup(1, post, 201, "a", "top", now=101)

    def test_expiry_keeps_ongoing_game_and_staff_can_record_result(self):
        game = self.game()
        self.store.expire(now=10000000000, inactivity=1)
        self.assertEqual(self.store.get_encounter(1, self.encounter)["status"], "closed")
        self.result(1, game, 999, "b", reason="staff recovery", staff=True, now=1000001)
        self.assertEqual(self.store.history(1, self.encounter)[0]["winner"], "b")

    def test_independent_expiration_and_player_deletion(self):
        post = self.store.create_post(1, 202, 42, 500, {}, now=100)
        game = self.game()
        self.matches.set_stats(1, game, 101, "a", "top", {"kills": 2})
        self.store.expire(now=501)
        self.assertEqual(self.store.get_post(1, post)["status"], "expired")
        self.store.delete_user(1000)
        history = self.store.history(1, self.encounter)
        top = next(slot for slot in history[0]["lineups"] if slot["side"] == "a" and slot["lane"] == "top")
        self.assertIsNone(top["user_id"])
        self.assertEqual(len(history[0]["stats"]), 1)

    def test_second_proposal_requires_both_representatives(self):
        game = self.game()
        self.result(1, game, 101, "a", now=300)
        proposal = self.store.propose(1, self.encounter, 101, 500, now=301)
        self.assertEqual(self.store.respond(1, proposal, 101, True, now=302), "pending")
        with self.assertRaises(module.TrainingError):
            self.store.prepare_game(1, self.encounter, 101, now=303)
        with self.assertRaises(module.TrainingError):
            self.store.respond(1, proposal, 999, True, now=304)
        self.assertEqual(self.store.respond(1, proposal, 102, True, now=305), "accepted")

    def test_accepted_proposal_cannot_be_reused_or_accumulated(self):
        first = self.game()
        self.result(1, first, 101, "a", now=300)
        proposal = self.store.propose(1, self.encounter, 101, 500, now=301)
        self.store.respond(1, proposal, 102, True, now=302)
        with self.assertRaises(module.TrainingError):
            self.store.propose(1, self.encounter, 101, 600, now=303)
        with self.assertRaises(module.TrainingError):
            self.store.respond(1, proposal, 102, True, now=303)
        second = self.store.history(1, self.encounter)[-1]
        self.assertEqual(second["status"], "preparing")
        self.assertEqual(len(second["lineups"]), 10)

    def test_acceptance_rolls_back_if_next_game_creation_fails(self):
        first = self.game()
        self.result(1, first, 101, "a", now=300)
        proposal = self.store.propose(1, self.encounter, 101, 500, now=301)
        with self.store.transaction() as db:
            db.execute("CREATE TRIGGER reject_next BEFORE INSERT ON match_games WHEN NEW.number=2 BEGIN SELECT RAISE(ABORT, 'simulated failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.respond(1, proposal, 102, True, now=302)
        self.assertEqual(len(self.store.history(1, self.encounter)), 1)
        pending = self.store.pending_proposal(1, self.encounter)
        self.assertEqual((pending["id"], pending["accepted_b"]), (proposal, 0))

    def test_both_lineups_confirmed_and_edits_invalidate_own_side(self):
        game = self.store.prepare_game(1, self.encounter, 101, now=200)
        for side, captain, base in (("a", 101, 1000), ("b", 102, 2000)):
            for i, lane in enumerate(module.LANES):
                self.store.set_slot(1, game, captain, side, lane, base + i)
        self.assertFalse(self.store.start_game(1, game, 101))
        self.store.set_slot(1, game, 101, "a", "top", 3333)
        self.assertFalse(self.store.start_game(1, game, 102))
        self.assertTrue(self.store.start_game(1, game, 101))

    def test_simultaneous_confirmations_start_exactly_once(self):
        game = self.store.prepare_game(1, self.encounter, 101, now=200)
        for side, captain, base in (("a", 101, 1000), ("b", 102, 2000)):
            for i, lane in enumerate(module.LANES):
                self.store.set_slot(1, game, captain, side, lane, base + i)
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(lambda actor: self.store.start_game(1, game, actor), (101, 102)))
        self.assertCountEqual(result, [False, True])
        self.assertEqual(self.store.history(1, self.encounter)[0]["status"], "playing")

    def test_player_can_change_sides_when_released_by_representative(self):
        game = self.store.prepare_game(1, self.encounter, 101, now=200)
        self.store.set_slot(1, game, 101, "a", "top", 5)
        self.store.clear_slot(1, game, 101, "top")
        self.store.set_slot(1, game, 102, "b", "mid", 5)
        self.assertEqual(self.store.history(1, self.encounter)[0]["lineups"], [{"side": "b", "lane": "mid", "user_id": 5}])

    def test_author_deletion_closes_open_publication(self):
        post = self.store.create_post(1, 202, 42, 1000, {}, now=100)
        self.store.delete_user(202)
        with self.assertRaises(module.TrainingError):
            self.store.match(1, post, 203, now=101)
        self.assertEqual(self.store.get_post(1, post)["status"], "cancelled")

    def test_team_identity_and_initial_rosters_are_stored(self):
        post = self.store.create_post(1, 200, 42, 1000, {"side": "team", "team_id": 10, "team_name": "Alpha"}, now=100)
        encounter = self.store.match(1, post, 201, now=101, team_b={"id": 11, "name": "Beta"}, lineup_a=[10, 11], lineup_b=[20, 21])
        game = self.store.prepare_game(1, encounter, 200, now=102)
        stored = self.store.get_encounter(1, encounter)
        self.assertEqual((stored["team_a_id"], stored["team_b_name"]), (10, "Beta"))
        self.assertEqual(len(self.store.history(1, encounter)[0]["lineups"]), 4)

    def test_close_reopen_and_late_result(self):
        game = self.game()
        self.store.close_encounter(1, self.encounter, 101, now=300)
        self.result(1, game, 101, "a", now=301)
        self.assertEqual(self.store.history(1, self.encounter)[0]["winner"], "a")
        self.store.reopen_encounter(1, self.encounter, 102, now=302)
        self.assertEqual(self.store.get_encounter(1, self.encounter)["status"], "active")

    def test_expiry_returns_controls_for_visual_disable(self):
        post = self.store.create_post(1, 202, 42, 500, {}, now=100)
        self.store.set_post_message(1, post, 77)
        expired = self.store.expire(now=501)[3]
        self.assertIn({"guild_id": 1, "channel_id": 42, "message_id": 77}, expired)

    def test_schema_initialization_is_idempotent(self):
        self.store.initialize()
        self.assertEqual(self.store.get_encounter(1, self.encounter)["post_id"], self.post)

    def test_existing_database_is_preserved_and_version_untouched(self):
        path = Path(self.tmp.name) / "existing.db"
        db = sqlite3.connect(path)
        try:
            db.execute("CREATE TABLE players(guild_id INTEGER, user_id INTEGER)")
            db.execute("INSERT INTO players VALUES(1,42)")
            db.execute("PRAGMA user_version=3")
            db.commit()
        finally:
            db.close()
        module.TrainingStore(path).initialize()
        with closing(sqlite3.connect(path)) as check:
            self.assertEqual(check.execute("SELECT * FROM players").fetchall(), [(1, 42)])
            self.assertEqual(check.execute("PRAGMA user_version").fetchone()[0], 3)

    def test_failed_schema_installation_rolls_back(self):
        path = Path(self.tmp.name) / "broken.db"
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE training_posts (legacy TEXT)")
            db.commit()
        with self.assertRaises(sqlite3.OperationalError):
            module.TrainingStore(path).initialize()
        with closing(sqlite3.connect(path)) as db:
            names = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            self.assertEqual(names, ["training_posts"])

    def test_blue_side_and_lineups_locked_when_game_starts(self):
        game = self.game()
        with self.assertRaises(module.TrainingError):
            self.store.set_blue_side(1, game, 101, "a")
        with self.assertRaises(module.TrainingError):
            self.store.set_slot(1, game, 101, "a", "top", 9876)
        self.assertEqual(self.store.history(1, self.encounter)[0]["blue_side"], "b")

    def test_void_game_preserves_reason_and_allows_new_proposal(self):
        game = self.store.prepare_game(1, self.encounter, 101, now=200)
        self.store.void_game(1, game, 101, "Not enough players", now=201)
        record = self.store.history(1, self.encounter)[0]
        self.assertEqual((record["status"], record["void_reason"]), ("void", "Not enough players"))
        self.store.propose(1, self.encounter, 101, 500, now=202)

    def test_only_staff_can_correct_and_reason_is_mandatory(self):
        game = self.game()
        self.result(1, game, 101, "a", now=300)
        with self.assertRaises(match_module.MatchError):
            self.result(1, game, 999, "b", staff=True, now=301)
        self.assertEqual(self.store.history(1, self.encounter)[0]["winner"], "a")


if __name__ == "__main__":
    unittest.main()
