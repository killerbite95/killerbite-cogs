"""Read-only inspection uses synthetic SQLite, never a production data path."""
import importlib.util
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


PATH = Path(__file__).resolve().parents[1] / "inhouses_lol" / "migration_inspect.py"
SPEC = importlib.util.spec_from_file_location("inhouses_migration_inspect", PATH)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class InspectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "source.sqlite"
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE match_games(id INTEGER PRIMARY KEY,guild_id INTEGER,mode TEXT);
                CREATE TABLE inhouse_queues(guild_id INTEGER);
                CREATE TABLE inhouse_reservations(guild_id INTEGER);
                CREATE TABLE players(guild_id INTEGER);
                CREATE TABLE rating_games(guild_id INTEGER,game_id INTEGER);
                CREATE TABLE nan_jobs(guild_id INTEGER,game_id INTEGER,status TEXT);
                CREATE TABLE arencup_jobs(guild_id INTEGER,game_id INTEGER);
                INSERT INTO match_games VALUES(1,10,'inhouse'),(2,10,'scrim'),(3,20,'inhouse');
                INSERT INTO inhouse_queues VALUES(10),(20);
                INSERT INTO players VALUES(10);
                INSERT INTO nan_jobs VALUES(10,1,'pending'),(10,2,'done');
                INSERT INTO arencup_jobs VALUES(10,2),(20,3);
            """)

    def test_counts_modalities_and_guilds_without_changing_source(self):
        before = self.path.read_bytes()
        report = MODULE.inspect_source(self.path)
        self.assertEqual(report["guilds"][10]["inhouse_matches"], 1)
        self.assertEqual(report["guilds"][10]["scrim_matches_excluded"], 1)
        self.assertEqual(report["guilds"][10]["nan_scrim_jobs_excluded"], 1)
        self.assertEqual(report["guilds"][20]["arencup_inhouse_jobs"], 1)
        self.assertTrue(report["nan_budget_requires_global_accounting"])
        self.assertEqual(before, self.path.read_bytes())

    def test_incomplete_database_is_rejected(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TABLE nan_jobs")
            db.commit()
        with self.assertRaises(MODULE.InspectionError):
            MODULE.inspect_source(self.path)

    def test_scrim_rating_requires_review(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("INSERT INTO rating_games VALUES(10,2)")
            db.commit()
        with self.assertRaisesRegex(MODULE.InspectionError, "non-Inhouse"):
            MODULE.inspect_source(self.path)

    def test_running_recognition_requires_review(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE nan_jobs SET status='running' WHERE game_id=1")
            db.commit()
        with self.assertRaisesRegex(MODULE.InspectionError, "still running"):
            MODULE.inspect_source(self.path)


class ExistingSchemaTests(unittest.TestCase):
    def test_inspection_accepts_real_current_schema_without_writing(self):
        from test_queue_store import training, match, queue
        from test_rating_store import rating, math
        from test_scrims_identity import MODULE as identity
        from test_nan_store import nan
        from test_arencup_store import store_module as arencup

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source.sqlite"
            identity.IdentityStore(path).initialize()
            training.TrainingStore(path).initialize()
            queue.QueueStore(path, match.MatchStore.create_inhouse_in_transaction).initialize()
            rating.RatingStore(path, math.RatingRules, math.rate_match).initialize()
            nan.NanStore(path).initialize()
            arencup.ArenCupStore(path).initialize()
            with closing(sqlite3.connect(path)) as db:
                db.execute("INSERT INTO match_games(guild_id,number,status,blue_side,created_at,mode) VALUES(10,1,'playing','a',100,'inhouse')")
                db.commit()
            before = path.read_bytes()
            report = MODULE.inspect_source(path)
            self.assertEqual(report["guilds"][10]["inhouse_matches"], 1)
            self.assertEqual(path.read_bytes(), before)
