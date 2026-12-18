"""Synthetic migration tests using the current database schema."""
import importlib.util
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from test_scrims_identity import MODULE as identity
from test_queue_store import training, queue, match
from test_rating_store import rating, math
from test_nan_store import nan
from test_arencup_store import store_module as arencup
from test_moderation_store import moderation

PATH = Path(__file__).resolve().parents[1] / "inhouses_lol" / "migration.py"
SPEC = importlib.util.spec_from_file_location("inhouses_migration", PATH)
MIGRATION = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MIGRATION)


def initialize(path):
    identity.IdentityStore(path).initialize()
    training.TrainingStore(path).initialize()
    queue.QueueStore(path, match.MatchStore.create_inhouse_in_transaction).initialize()
    rating.RatingStore(path, math.RatingRules, math.rate_match).initialize()
    moderation.ModerationStore(path, queue.QueueStore._cancel_reservation).initialize()
    nan.NanStore(path).initialize()
    arencup.ArenCupStore(path).initialize()


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = Path(self.tmp.name) / "source.sqlite"
        self.target = Path(self.tmp.name) / "target.sqlite"
        initialize(self.source)
        initialize(self.target)
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("INSERT INTO match_games(id,guild_id,number,status,blue_side,created_at,mode) VALUES(1,1,1,'playing','a',100,'inhouse')")
            db.execute("INSERT INTO match_games(id,guild_id,number,status,blue_side,created_at,mode) VALUES(2,1,1,'playing','a',100,'scrim')")
            db.execute("INSERT INTO match_lineups VALUES(1,'a','top',10)")
            db.execute("INSERT INTO match_lineups VALUES(2,'a','top',20)")
            db.execute("INSERT INTO inhouse_queues(guild_id,name,channel_id) VALUES(1,'Queue',10)")
            db.commit()

    def test_selects_inhouses_only_and_is_idempotent(self):
        before = self.source.read_bytes()
        self.assertTrue(MIGRATION.migrate(self.source, self.target, now=123))
        self.assertFalse(MIGRATION.migrate(self.source, self.target, now=124))
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute("SELECT id,mode FROM match_games").fetchall(), [(1, "inhouse")])
            self.assertEqual(db.execute("SELECT user_id FROM match_lineups").fetchall(), [(10,)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM inhouse_queues").fetchone()[0], 1)
            self.assertGreaterEqual(db.execute("SELECT seq FROM sqlite_sequence WHERE name='match_games'").fetchone()[0], 2)
        self.assertEqual(before, self.source.read_bytes())

    def test_conflict_rolls_back_all_prior_copies(self):
        with closing(sqlite3.connect(self.target)) as db:
            db.execute("INSERT INTO inhouse_queues(guild_id,name,channel_id) VALUES(9,'Existing',10)")
            db.commit()
        before = self.source.read_bytes()
        with self.assertRaises(MIGRATION.MigrationError):
            MIGRATION.migrate(self.source, self.target, now=123)
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM match_games").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM inhouse_queues").fetchone()[0], 1)
        self.assertEqual(before, self.source.read_bytes())

    def test_rating_history_is_preserved_and_scrim_rating_is_rejected(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("INSERT INTO rating_rules(id,guild_id,scope_id,version,parameters) VALUES(1,1,0,1,'{}')")
            db.execute("INSERT INTO rating_games VALUES(1,1,0,1)")
            db.execute("INSERT INTO rating_players VALUES(1,10,'synthetic')")
            db.execute("INSERT INTO rating_profiles VALUES(1,0,'synthetic',1016,1,1,0,1)")
            db.execute("INSERT INTO rating_movements VALUES(1,0,1,'synthetic','a',1000,16,1016)")
            db.commit()
        self.assertTrue(MIGRATION.migrate(self.source, self.target, now=123))
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute("SELECT rating,games,wins FROM rating_profiles").fetchone(), (1016, 1, 1))
            self.assertEqual(db.execute("SELECT before,delta,after FROM rating_movements").fetchone(), (1000, 16, 1016))

    def test_nan_jobs_exclude_scrim(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("INSERT INTO nan_jobs(id,guild_id,game_id,actor_id,image_hash,image,status,result_revision,created_at) VALUES(1,1,1,10,'a',X'00','pending',0,100)")
            db.execute("INSERT INTO nan_jobs(id,guild_id,game_id,actor_id,image_hash,image,status,result_revision,created_at) VALUES(2,1,2,20,'b',X'01','pending',0,100)")
            db.commit()
        self.assertTrue(MIGRATION.migrate(self.source, self.target, now=123))
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute("SELECT id,game_id FROM nan_jobs").fetchall(), [(1, 1)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM nan_policy").fetchone()[0], 0)

    def test_cross_match_photo_is_rejected_without_writing(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("INSERT INTO nan_jobs(id,guild_id,game_id,actor_id,image_hash,image,status,result_revision,created_at) VALUES(1,1,1,10,'a',X'00','pending',0,100)")
            db.execute("INSERT INTO match_photos(id,guild_id,game_id,actor_id,channel_id,message_id,url,created_at) VALUES(1,1,2,20,1,1,'example',100)")
            db.execute("INSERT INTO nan_job_photos VALUES(1,1)")
            db.commit()
        with self.assertRaisesRegex(MIGRATION.MigrationError, "different match"):
            MIGRATION.migrate(self.source, self.target, now=123)
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM match_games").fetchone()[0], 0)

    def test_interrupted_inhouse_recognition_is_preserved_as_pending(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("INSERT INTO nan_jobs(id,guild_id,game_id,actor_id,image_hash,image,status,result_revision,created_at,running_pid) VALUES(1,1,1,10,'a',X'00','running',0,100,1234)")
            db.commit()
        self.assertTrue(MIGRATION.migrate(self.source, self.target, now=123))
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute("SELECT status,running_pid FROM nan_jobs").fetchone(), ("pending", None))
        with closing(sqlite3.connect(self.source)) as db:
            self.assertEqual(db.execute("SELECT status,running_pid FROM nan_jobs").fetchone(), ("running", 1234))
