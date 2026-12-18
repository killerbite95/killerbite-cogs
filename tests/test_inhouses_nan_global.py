"""Synthetic tests for the instance-level NaN ledger; no HTTP calls."""
import importlib.util
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / "inhouses_lol" / "nan_global.py"
SPEC = importlib.util.spec_from_file_location("inhouses_nan_global", PATH)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class NanLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = Path(self.tmp.name) / "old.sqlite"
        self.destination = Path(self.tmp.name) / "global.sqlite"
        with closing(sqlite3.connect(self.source)) as db:
            db.executescript("""
            CREATE TABLE match_games(id INTEGER,guild_id INTEGER,mode TEXT);
            CREATE TABLE nan_jobs(id INTEGER,guild_id INTEGER,game_id INTEGER,image BLOB,observations TEXT);
            CREATE TABLE nan_policy(id INTEGER,owner_id INTEGER,models TEXT,allowed_until INTEGER,primary_daily_limit INTEGER,fallback_daily_limit INTEGER,fallback_enabled INTEGER,allow_other_models INTEGER,billing_authorized INTEGER);
            CREATE TABLE nan_primary_reservations(id INTEGER,job_id INTEGER,reserved_at INTEGER,calls INTEGER);
            CREATE TABLE nan_paid_reservations(job_id INTEGER,reserved_at INTEGER);
            CREATE TABLE nan_call_usage(token TEXT,job_id INTEGER,model TEXT,started_at INTEGER,status TEXT,prompt_tokens INTEGER,completion_tokens INTEGER,total_tokens INTEGER);
            INSERT INTO match_games VALUES(1,1,'inhouse'),(2,1,'scrim');
            INSERT INTO nan_jobs VALUES(11,1,1,X'0102','private'),(12,1,2,X'0304','private');
            INSERT INTO nan_policy VALUES(1,99,'["a","b","c"]',999999,30,3,1,1,1);
            INSERT INTO nan_primary_reservations VALUES(1,11,100,3),(2,12,100,3),(3,999,100,3);
            INSERT INTO nan_paid_reservations VALUES(12,100),(999,100);
            INSERT INTO nan_call_usage VALUES('internal-lease',999,'model',100,'unknown',NULL,NULL,NULL);
            """)
        self.ledger = MODULE.NanGlobalLedger(self.destination)
        self.ledger.initialize()

    def test_import_classifies_all_reservations_without_copying_private_jobs(self):
        before = self.source.read_bytes()
        self.assertTrue(self.ledger.import_legacy(self.source, now=101))
        self.assertFalse(self.ledger.import_legacy(self.source, now=102))
        self.assertEqual(self.ledger.daily_reservations(now=102), {"primary": 9, "fallback": 2})
        with closing(sqlite3.connect(self.destination)) as db:
            rows = db.execute("SELECT category,inhouse_job_id,kind FROM global_reservations ORDER BY source_key").fetchall()
            self.assertIn(("inhouse", 11, "primary"), rows)
            self.assertIn(("scrim", None, "primary"), rows)
            self.assertIn(("ambiguous", None, "primary"), rows)
            self.assertIn(("scrim", None, "fallback"), rows)
            self.assertEqual(db.execute("SELECT status FROM global_calls").fetchone()[0], "unknown")
            self.assertNotIn("internal-lease", db.execute("SELECT source_key FROM global_calls").fetchone()[0])
        self.assertNotIn(b"private", self.destination.read_bytes())
        self.assertEqual(before, self.source.read_bytes())

    def test_policy_conflict_rolls_back_import(self):
        with self.ledger.transaction() as db:
            db.execute("INSERT INTO global_policy VALUES(1,1,'[]',0,0,0,0,0,0)")
        with self.assertRaises(MODULE.GlobalLedgerError):
            self.ledger.import_legacy(self.source, now=101)
        with self.ledger.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM global_imports").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM global_reservations").fetchone()[0], 0)

    def test_reservations_age_out_only_at_utc_day_boundary(self):
        self.ledger.import_legacy(self.source, now=101)
        self.assertEqual(self.ledger.daily_reservations(now=86399)["primary"], 9)
        self.assertEqual(self.ledger.daily_reservations(now=86400)["primary"], 0)

    def test_concurrent_reservations_cannot_exceed_global_limit(self):
        self.ledger.import_legacy(self.source, now=101)
        with self.ledger.transaction() as db:
            db.execute("UPDATE global_policy SET primary_daily_limit=12")
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda number: self.ledger.reserve(f"new:{number}", "primary", "inhouse", number + 20, now=102), range(8)))
        self.assertEqual(sum(results), 1)
        self.assertEqual(self.ledger.daily_reservations(now=103)["primary"], 12)

    def test_only_owner_can_resolve_ambiguous_reservation(self):
        self.ledger.import_legacy(self.source, now=101)
        with self.assertRaises(PermissionError):
            self.ledger.resolve("scrims_lol:primary:3", 100, now=102)
        self.assertEqual(self.ledger.daily_reservations(now=102)["primary"], 9)
        self.assertTrue(self.ledger.resolve("scrims_lol:primary:3", 99, now=102))
        self.assertEqual(self.ledger.daily_reservations(now=102)["primary"], 6)
        self.assertFalse(self.ledger.resolve("scrims_lol:primary:3", 99, now=103))
