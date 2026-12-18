import ast
import importlib.util
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scrims_lol" / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

training = load("phase3_training", "training_store.py")
matches = load("phase3_matches", "match_store.py")


class MatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "test.db"
        self.training = training.TrainingStore(self.path)
        self.training.initialize()
        self.matches = matches.MatchStore(self.path)
        self.lineup = [{"side": side, "lane": lane, "user_id": base + i}
                       for side, base in (("a", 100), ("b", 200)) for i, lane in enumerate(training.LANES)]
        self.game = self.matches.create_inhouse(1, self.lineup, now=100)

    def test_confirm_dispute_and_idempotent_retries(self):
        report = self.matches.report(1, self.game, 100, "a", "r1", now=101)
        self.assertEqual(self.matches.report(1, self.game, 100, "a", "r1", now=102), report)
        with self.assertRaises(matches.MatchError):
            self.matches.respond(1, self.game, 101, report, True, now=102)
        decision = self.matches.respond(1, self.game, 200, report, False, "d1", now=103)
        self.assertEqual(self.matches.respond(1, self.game, 200, report, False, "d1", now=104), decision)
        with self.assertRaises(matches.MatchError):
            self.matches.respond(1, self.game, 200, report, True, now=105)
        self.matches.staff_result(1, self.game, 999, "b", "reviewed", "s1", now=106)
        self.assertEqual(self.matches.player_history(1, 100)[0]["winner"], "b")
        self.assertEqual([e["action"] for e in self.matches.result_history(1, self.game)], ["report", "dispute", "staff_result"])

    def test_confirmation_and_history_are_guild_scoped(self):
        report = self.matches.report(1, self.game, 100, "a", now=101)
        with self.assertRaises(matches.MatchError):
            self.matches.respond(2, self.game, 200, report, True, now=102)
        self.matches.respond(1, self.game, 200, report, True, now=102)
        self.assertEqual(self.matches.player_history(1, 100, "inhouse")[0]["winner"], "a")
        self.assertEqual(self.matches.player_history(2, 100), [])
        self.assertEqual(self.matches.player_history(1, 100, "scrim"), [])

    def test_only_participant_and_opponent_can_confirm(self):
        with self.assertRaises(matches.MatchError):
            self.matches.report(1, self.game, 999, "a")
        report = self.matches.report(1, self.game, 100, "a")
        with self.assertRaises(matches.MatchError):
            self.matches.respond(1, self.game, 999, report, True)
        with self.assertRaises(matches.MatchError):
            self.matches.respond(1, self.game, 101, report, True)
        self.assertEqual(self.matches.pending_result(1, self.game)["state"], "pending")

    def test_duplicate_confirmation_is_idempotent(self):
        report = self.matches.report(1, self.game, 100, "a")
        first = self.matches.respond(1, self.game, 200, report, True)
        second = self.matches.respond(1, self.game, 200, report, True)
        self.assertEqual(first, second)
        self.assertEqual(len(self.matches.result_history(1, self.game)), 2)

    def test_pending_report_survives_restart(self):
        report = self.matches.report(1, self.game, 100, "a", "request")
        restarted = matches.MatchStore(self.path)
        self.assertEqual(restarted.pending_result(1, self.game)["report_id"], report)
        restarted.respond(1, self.game, 200, report, True, "response")
        self.assertEqual(restarted.player_history(1, 100)[0]["result_state"], "confirmed")

    def test_simultaneous_confirmations_record_only_one_result(self):
        report = self.matches.report(1, self.game, 100, "a")
        def confirm(actor):
            try:
                self.matches.respond(1, self.game, actor, report, True)
                return "ok"
            except matches.MatchError:
                return "closed"
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(confirm, (200, 201))), ["ok", "closed"])
        self.assertEqual(len(self.matches.result_history(1, self.game)), 2)

    def test_staff_void_preserves_history(self):
        report = self.matches.report(1, self.game, 100, "a")
        self.matches.respond(1, self.game, 200, report, True)
        self.matches.staff_void(1, self.game, 999, "wrong game")
        history = self.matches.result_history(1, self.game)
        self.assertEqual([row["action"] for row in history], ["report", "confirm", "staff_void"])
        self.assertEqual(self.matches.player_history(1, 100)[0]["status"], "void")

    def test_creation_and_photo_are_idempotent(self):
        self.matches.staff_void(1, self.game, 999, "test setup")
        game = self.matches.create_inhouse(1, self.lineup, request_key="create-1")
        self.assertEqual(self.matches.create_inhouse(1, list(reversed(self.lineup)), request_key="create-1"), game)
        first = self.matches.add_photo(1, game, 100, 4, 5, "https://test")
        self.assertEqual(self.matches.add_photo(1, game, 100, 4, 5, "https://test"), first)
        changed = [dict(p) for p in self.lineup]
        changed[0]["user_id"] = 9999
        with self.assertRaises(matches.MatchError):
            self.matches.create_inhouse(1, changed, request_key="create-1")
        self.training.delete_user(100)
        self.assertEqual(self.matches.create_inhouse(1, self.lineup, request_key="create-1"), game)
        self.assertEqual(self.matches.player_history(1, 100), [])
        with self.training.transaction() as db:
            self.assertNotIn("100", db.execute("SELECT payload FROM match_create_requests WHERE request_key='create-1'").fetchone()[0])

    def test_duplicate_report_new_key_cannot_be_reused_elsewhere(self):
        report = self.matches.report(1, self.game, 100, "a", "r1")
        self.matches.report(1, self.game, 100, "a", "r2")
        self.matches.respond(1, self.game, 200, report, True)
        later = self.matches.create_inhouse(1, self.lineup)
        with self.assertRaises(matches.MatchError):
            self.matches.report(1, later, 100, "a", "r2")

    def test_admin_resolution_refreshes_encounter_activity(self):
        post = self.training.create_post(1, 301, 2, 1000, {}, now=100)
        encounter = self.training.match(1, post, 302, now=101)
        game = self.training.prepare_game(1, encounter, 301, now=102)
        for side, captain, base in (("a", 301, 100), ("b", 302, 200)):
            for i, lane in enumerate(training.LANES):
                self.training.set_slot(1, game, captain, side, lane, base + i)
        self.training.start_game(1, game, 301)
        self.training.start_game(1, game, 302)
        self.matches.staff_result(1, game, 999, "a", "resolved", now=2000000000)
        self.assertEqual(self.training.get_encounter(1, encounter)["last_activity"], 2000000000)
        self.matches.staff_void(1, game, 999, "invalid", now=2000000010)
        self.assertEqual(self.training.get_encounter(1, encounter)["last_activity"], 2000000010)

    def test_duplicate_decision_new_key_is_reserved(self):
        report = self.matches.report(1, self.game, 100, "a", "report-key")
        first = self.matches.respond(1, self.game, 200, report, True, "first-key")
        self.assertEqual(self.matches.respond(1, self.game, 200, report, True, "second-key"), first)
        another = self.matches.create_inhouse(1, self.lineup)
        other_report = self.matches.report(1, another, 100, "b")
        with self.assertRaises(matches.MatchError):
            self.matches.respond(1, another, 200, other_report, True, "second-key")

    def test_duplicate_staff_action_reserves_new_key(self):
        first = self.matches.staff_result(1, self.game, 999, "a", "reviewed", "staff-1")
        self.assertEqual(self.matches.staff_result(1, self.game, 999, "a", "reviewed", "staff-2"), first)
        another = self.matches.create_inhouse(1, self.lineup)
        with self.assertRaises(matches.MatchError):
            self.matches.staff_result(1, another, 999, "a", "reviewed", "staff-2")

    def test_correction_of_older_match_never_changes_later_match(self):
        report = self.matches.report(1, self.game, 100, "a", now=101)
        self.matches.respond(1, self.game, 200, report, True, now=102)
        later = self.matches.create_inhouse(1, self.lineup, now=103)
        report2 = self.matches.report(1, later, 100, "b", now=104)
        self.matches.respond(1, later, 200, report2, True, now=105)
        before = self.matches.result_history(1, later)
        self.matches.staff_result(1, self.game, 999, "b", "corrected", now=106)
        self.assertEqual(before, self.matches.result_history(1, later))
        self.assertEqual(self.matches.player_history(1, 100)[0]["winner"], "b")

    def test_synthetic_v2_migration_preserves_ids_and_references(self):
        path = Path(self.tmp.name) / "v2.db"
        source = ast.parse((ROOT / "scrims_lol" / "training_store.py").read_text(encoding="utf-8"))
        cls = next(n for n in source.body if isinstance(n, ast.ClassDef) and n.name == "TrainingStore")
        init = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "initialize")
        assignment = next(n for n in ast.walk(init) if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "statements" for t in n.targets))
        statements = ast.literal_eval(assignment.value)
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("CREATE TABLE training_schema(version INTEGER NOT NULL)")
            db.execute("INSERT INTO training_schema VALUES(2)")
            for statement in statements:
                db.execute(statement)
            for statement in ("ALTER TABLE training_proposals ADD COLUMN previous_game_id INTEGER REFERENCES training_games(id)", "ALTER TABLE training_games ADD COLUMN confirmed_a INTEGER NOT NULL DEFAULT 0", "ALTER TABLE training_games ADD COLUMN confirmed_b INTEGER NOT NULL DEFAULT 0", "ALTER TABLE training_encounters ADD COLUMN team_a_id INTEGER", "ALTER TABLE training_encounters ADD COLUMN team_b_id INTEGER", "ALTER TABLE training_encounters ADD COLUMN team_a_name TEXT", "ALTER TABLE training_encounters ADD COLUMN team_b_name TEXT", "CREATE TABLE training_controls (guild_id INTEGER NOT NULL, message_id INTEGER NOT NULL, encounter_id INTEGER NOT NULL, game_id INTEGER, proposal_id INTEGER, PRIMARY KEY(guild_id,message_id), FOREIGN KEY(guild_id,encounter_id) REFERENCES training_encounters(guild_id,id))"):
                db.execute(statement)
            db.execute("INSERT INTO training_posts VALUES(9,1,1,2,3,200,200,'{}','matched')")
            db.execute("INSERT INTO training_encounters(id,guild_id,post_id,captain_a,captain_b,status,last_activity) VALUES(10,1,9,1,2,'active',100)")
            db.execute("INSERT INTO training_games(id,guild_id,encounter_id,number,status,blue_side,winner,created_at) VALUES(11,1,10,1,'finished','a','a',100)")
            db.execute("INSERT INTO training_lineups VALUES(11,'a','top',123)")
            db.execute("INSERT INTO training_stats VALUES(11,'a','top','{\"kills\":4}')")
            db.execute("INSERT INTO training_photos(guild_id,game_id,channel_id,message_id,url,created_at) VALUES(1,11,2,3,'https://test',100)")
            db.execute("INSERT INTO training_results(guild_id,game_id,old_winner,new_winner,reason,created_at) VALUES(1,11,NULL,'a','',100)")
            db.execute("INSERT INTO training_proposals(id,guild_id,encounter_id,expires_at,status,previous_game_id) VALUES(12,1,10,200,'pending',11)")
            db.execute("INSERT INTO training_controls VALUES(1,13,10,11,12)")
            db.commit()
        store = training.TrainingStore(path)
        store.initialize()
        store.initialize()
        game = store.history(1, 10)[0]
        self.assertEqual((game["id"], game["winner"], game["lineups"][0]["user_id"]), (11, "a", 123))
        self.assertEqual(len(game["photos"]), 1)
        self.assertEqual(len(game["stats"]), 1)
        self.assertEqual(store.pending_proposal(1, 10)["previous_game_id"], 11)
        self.assertEqual(store.get_control(1, 13)["proposal_id"], 12)
        with store.transaction() as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(db.execute("SELECT id FROM match_results WHERE game_id=11").fetchone()[0], 1)
