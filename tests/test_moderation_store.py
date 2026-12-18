import importlib.util
import tempfile
import time
import unittest
from pathlib import Path

from test_queue_store import match, queue, training

spec = importlib.util.spec_from_file_location("moderation_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "moderation_store.py")
moderation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(moderation)


class ModerationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "test.db"
        self.mod = moderation.ModerationStore(path, queue.QueueStore._cancel_reservation)
        self.training = training.TrainingStore(path, self.mod)
        self.training.initialize()
        self.queues = queue.QueueStore(path, match.MatchStore.create_inhouse_in_transaction, moderation=self.mod)
        self.queues.initialize()
        self.mod.initialize()
        self.mod.initialize()
        self.q = self.queues.create_queue(1, "Ranked", 100)
        self.now = int(time.time())

    def test_suspension_blocks_signup_queue_and_expires(self):
        case = self.mod.suspend(1, 100, 999, "reason", 60, now=self.now)
        with self.assertRaises(queue.QueueError):
            self.queues.join(1, self.q, 100, "top", now=self.now+1)
        with self.assertRaises(training.TrainingError):
            self.training.create_post(1, 100, 200, self.now+500, {}, now=self.now+1)
        self.queues.join(1, self.q, 100, "top", now=self.now+61)
        self.assertEqual(self.mod.history(1)[0]["suspension_id"], case["id"])
        self.assertEqual(self.mod.history(2), [])

    def test_suspend_ready_player_cancels_without_requeueing_them(self):
        for i in range(10):
            self.queues.join(1, self.q, 100+i, queue.LANES[i % 5], now=self.now+i)
        reservation = self.queues.reserve(1, self.q, now=self.now+20)
        self.queues.ready(1, reservation, 100, True, now=self.now+21)
        self.queues.ready(1, reservation, 101, True, now=self.now+21)
        case = self.mod.suspend(1, 100, 999, "reason", 60, now=self.now+22)
        self.assertEqual(case["reservations"][0]["id"], reservation)
        self.assertEqual([x["user_id"] for x in self.queues.get_queue(1, self.q)["entries"]], [101])
        self.mod.revoke(1, case["id"], 999, "appeal", now=self.now+23)
        self.queues.join(1, self.q, 100, "top", now=self.now+24)

    def test_delete_redacts_user_and_reason(self):
        case = self.mod.suspend(1, 100, 999, "private detail", 60, now=self.now)
        self.mod.delete_user(100)
        with self.mod.transaction() as db:
            row = db.execute("SELECT user_id,reason FROM moderation_suspensions WHERE id=?", (case["id"],)).fetchone()
            self.assertEqual(tuple(row), (None, ""))

    def test_suspensions_are_guild_scoped_and_do_not_touch_mmr(self):
        case = self.mod.suspend(1, 100, 999, "reason", 60, now=self.now)
        other = self.queues.create_queue(2, "Other", 200)
        self.queues.join(2, other, 100, "top", now=self.now+1)
        with self.assertRaises(ValueError):
            self.mod.revoke(2, case["id"], 999, "wrong guild", now=self.now+1)
        with self.assertRaises(ValueError):
            self.mod.suspend(1, 100, 999, "duplicate", 60, now=self.now+1)
        self.assertEqual(len(self.mod.history(1)), 1)

    def test_queue_admin_actions_are_recorded_in_same_database(self):
        qid = self.queues.create_queue(1, "Admin-created", 200, actor_id=999)
        self.queues.configure(1, qid, False, actor_id=999)
        actions = self.mod.history(1)
        self.assertEqual({row["action"] for row in actions}, {"queue_create", "queue_config"})
        self.assertTrue(all(row["actor_id"] == 999 for row in actions))

    def test_move_queue_controls_rejects_stale_bindings(self):
        self.queues.set_message(1, self.q, 500)
        self.queues.move_message(1, self.q, 100, 500, 101, 501, 999)
        self.assertIsNone(self.queues.queue_by_message(1, 500))
        self.assertEqual(self.queues.queue_by_message(1, 501), self.q)
        with self.assertRaises(queue.QueueError):
            self.queues.move_message(1, self.q, 100, 500, 102, 502, 999)
        self.assertEqual(self.queues.get_queue(1, self.q)["channel_id"], 101)
