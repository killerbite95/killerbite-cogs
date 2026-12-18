import importlib.util
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "scrims_lol"
def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

training = load("queue_test_training", "training_store.py")
match = load("queue_test_match", "match_store.py")
queue = load("queue_test_queue", "queue_store.py")


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "test.db"
        training.TrainingStore(self.path).initialize()
        self.store = queue.QueueStore(self.path, match.MatchStore.create_inhouse_in_transaction)
        self.store.initialize()
        self.q = self.store.create_queue(1, "Ranked", 100)
        self.matches = match.MatchStore(self.path)

    def fill(self):
        for i in range(10):
            self.store.join(1, self.q, 100 + i, queue.LANES[i % 5], now=10 + i)

    def test_queue_reservation_and_atomic_start(self):
        self.fill()
        reservation = self.store.reserve(1, self.q, now=50)
        players = self.store.get_reservation(1, reservation)["players"]
        def ready(player):
            return self.store.ready(1, reservation, player["user_id"], True, now=51)
        with ThreadPoolExecutor(max_workers=10) as pool:
            outcomes = list(pool.map(ready, players))
        started = [r for r in outcomes if r["status"] == "started"]
        self.assertEqual(len(started), 1)
        match_id = started[0]["match_id"]
        self.assertEqual(len(self.matches.player_history(1, 100)), 1)
        self.assertEqual(self.store.ready(1, reservation, 100, True, now=52)["match_id"], match_id)
        with self.assertRaises(queue.QueueError):
            self.store.join(1, self.q, 100, "top")

    def test_decline_restores_only_confirmed_with_priority(self):
        self.fill()
        reservation = self.store.reserve(1, self.q, now=50)
        self.store.ready(1, reservation, 100, True, now=51)
        self.store.ready(1, reservation, 101, True, now=51)
        self.store.ready(1, reservation, 102, False, now=52)
        entries = self.store.get_queue(1, self.q)["entries"]
        self.assertEqual([(x["user_id"], x["joined_at"]) for x in entries], [(100, 10), (101, 11)])

    def test_restart_expiry_restores_confirmed(self):
        self.fill()
        reservation = self.store.reserve(1, self.q, now=50)
        self.store.ready(1, reservation, 100, True, now=51)
        restarted = queue.QueueStore(self.path, match.MatchStore.create_inhouse_in_transaction)
        self.assertEqual(restarted.pending()[0]["id"], reservation)
        restarted.expire(now=171)
        self.assertEqual(restarted.get_queue(1, self.q)["entries"][0]["user_id"], 100)

    def test_dashboard_pending_reservations_are_guild_scoped(self):
        self.fill()
        reservation = self.store.reserve(1, self.q, now=50)
        self.assertEqual([row["id"] for row in self.store.pending_for_guild(1)], [reservation])
        self.assertEqual(self.store.pending_for_guild(2), [])
        self.assertNotIn("guild_id", self.store.pending_for_guild(1)[0])

    def test_duo_never_split_and_other_queues_are_isolated(self):
        self.fill()
        invite = self.store.invite(1, self.q, 100, 101)
        self.store.respond_invite(1, invite, 101, True)
        q2 = self.store.create_queue(1, "Other", 101)
        with self.assertRaises(queue.QueueError):
            self.store.join(1, q2, 100, "top")
        reservation = self.store.reserve(1, self.q, now=50)
        players = self.store.get_reservation(1, reservation)["players"]
        self.assertEqual(next(p["side"] for p in players if p["user_id"] == 100), next(p["side"] for p in players if p["user_id"] == 101))

    def test_conflicting_positions_do_not_reserve(self):
        for i in range(10):
            self.store.join(1, self.q, 100 + i, "top", now=10 + i)
        self.assertIsNone(self.store.reserve(1, self.q, now=50))
        self.assertEqual(len(self.store.get_queue(1, self.q)["entries"]), 10)

    def test_test_mode_excluded_from_profile(self):
        qid = self.store.create_queue(2, "Test", 200, test_mode=True)
        for i in range(10):
            self.store.join(2, qid, 100 + i, queue.LANES[i % 5], now=10 + i)
        reservation = self.store.reserve(2, qid, now=50)
        for i in range(10):
            self.store.ready(2, reservation, 100 + i, True, now=51)
        self.assertEqual(self.matches.player_history(2, 100), [])

    def test_concurrent_join_across_queues_and_guild_isolation(self):
        other = self.store.create_queue(1, "Other", 101)
        def join(qid):
            try:
                self.store.join(1, qid, 100, "top")
                return True
            except queue.QueueError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(join, (self.q, other))), [False, True])
        elsewhere = self.store.create_queue(2, "Elsewhere", 102)
        self.store.join(2, elsewhere, 100, "top")
        self.assertEqual(len(self.store.get_queue(2, elsewhere)["entries"]), 1)

    def test_recover_active_reservation_after_restart(self):
        self.fill()
        self.assertEqual(self.store.queues_ready_to_match(), [{"guild_id": 1, "id": self.q}])
        reservation = self.store.reserve(1, self.q, now=50)
        restarted = queue.QueueStore(self.path, match.MatchStore.create_inhouse_in_transaction)
        self.assertEqual(restarted.player_reservations(1, 100)[0]["id"], reservation)
        self.assertEqual(restarted.player_reservations(2, 100), [])
        for i in range(10):
            restarted.ready(1, reservation, 100 + i, True, now=51)
        self.assertEqual(restarted.player_reservations(1, 100)[0]["status"], "started")

    def test_later_players_can_complete_positions(self):
        for i in range(8):
            self.store.join(1, self.q, 100 + i, "top", now=i)
        for i, lane in enumerate(queue.LANES * 2):
            self.store.join(1, self.q, 200 + i, lane, now=20+i)
        reservation = self.store.reserve(1, self.q, now=50)
        players = self.store.get_reservation(1, reservation)["players"]
        self.assertEqual(len(players), 10)
        self.assertIn(100, [p["user_id"] for p in players])

    def test_confirm_then_reject_does_not_requeue_rejecter(self):
        self.fill()
        reservation = self.store.reserve(1, self.q, now=50)
        self.store.ready(1, reservation, 100, True, now=51)
        self.store.ready(1, reservation, 100, False, now=52)
        self.assertEqual(self.store.get_queue(1, self.q)["entries"], [])

    def test_duo_waits_for_missing_partner_or_can_dissolve(self):
        self.fill()
        invite = self.store.invite(1, self.q, 100, 101)
        self.store.respond_invite(1, invite, 101, True)
        reservation = self.store.reserve(1, self.q, now=50)
        self.store.ready(1, reservation, 100, True, now=51)
        self.store.ready(1, reservation, 101, False, now=52)
        self.assertEqual(self.store.get_queue(1, self.q)["entries"][0]["duo_id"], 101)
        self.store.join(1, self.q, 101, "jungle", now=53)
        self.assertEqual({x["user_id"]: x["duo_id"] for x in self.store.get_queue(1, self.q)["entries"]}, {100: 101, 101: 100})
        self.store.dissolve_duo(1, self.q, 100)
        self.assertTrue(all(x["duo_id"] is None for x in self.store.get_queue(1, self.q)["entries"]))

    def test_leaving_old_queue_does_not_break_partners_new_duo(self):
        self.fill()
        invite = self.store.invite(1, self.q, 100, 101)
        self.store.respond_invite(1, invite, 101, True)
        reservation = self.store.reserve(1, self.q, now=50)
        self.store.ready(1, reservation, 100, True, now=51)
        self.store.ready(1, reservation, 101, False, now=52)
        other = self.store.create_queue(1, "Other", 101)
        self.store.join(1, other, 101, "top")
        self.store.join(1, other, 999, "jungle")
        invite = self.store.invite(1, other, 101, 999)
        self.store.respond_invite(1, invite, 999, True)
        self.store.leave(1, self.q, 100)
        self.assertEqual({e["user_id"]: e["duo_id"] for e in self.store.get_queue(1, other)["entries"]}, {101: 999, 999: 101})

    def test_dissolve_old_duo_does_not_break_partners_new_duo(self):
        self.fill()
        invite = self.store.invite(1, self.q, 100, 101)
        self.store.respond_invite(1, invite, 101, True)
        reservation = self.store.reserve(1, self.q, now=50)
        self.store.ready(1, reservation, 100, True, now=51)
        self.store.ready(1, reservation, 101, False, now=52)
        other = self.store.create_queue(1, "Other", 101)
        self.store.join(1, other, 101, "top")
        self.store.join(1, other, 999, "jungle")
        invite = self.store.invite(1, other, 101, 999)
        self.store.respond_invite(1, invite, 999, True)
        self.store.dissolve_duo(1, self.q, 100)
        self.assertEqual({e["user_id"]: e["duo_id"] for e in self.store.get_queue(1, other)["entries"]}, {101: 999, 999: 101})

    def test_closing_cancels_ready_by_default_and_can_preserve_it(self):
        self.fill()
        reservation = self.store.reserve(1, self.q, now=50)
        self.store.configure(1, self.q, False)
        self.assertEqual(self.store.get_reservation(1, reservation)["status"], "cancelled")
        with self.assertRaises(queue.QueueError):
            self.store.ready(1, reservation, 100, True, now=51)
        self.store.configure(1, self.q, True)
        self.fill()
        preserved = self.store.reserve(1, self.q, now=60)
        self.store.configure(1, self.q, False, cancel_pending=False)
        self.assertEqual(self.store.ready(1, preserved, 100, True, now=61)["status"], "ready")

    def test_notice_cannot_be_overwritten(self):
        self.fill()
        reservation = self.store.reserve(1, self.q, now=50)
        self.store.set_notice(1, reservation, 1000, 1001)
        with self.assertRaises(queue.QueueError):
            self.store.set_notice(1, reservation, 1000, 1002)
        self.assertEqual(self.store.reservation_by_notice(1, 1001), reservation)

    def test_simultaneous_notice_binding_has_one_winner(self):
        self.fill()
        reservation = self.store.reserve(1, self.q, now=50)
        def bind(message):
            try:
                self.store.set_notice(1, reservation, 1000, message)
                return message
            except queue.QueueError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(bind, (1001, 1002)))
        self.assertEqual(sum(value is not None for value in result), 1)
        self.assertEqual(self.store.reservation_by_notice(1, next(value for value in result if value)), reservation)

    def test_user_references_cover_waiting_and_historical_notices(self):
        self.fill()
        reservation = self.store.reserve(1, self.q, now=50)
        self.store.set_notice(1, reservation, 1000, 1001)
        refs = self.store.user_references(100)
        self.assertEqual(refs["reservations"][0]["notice_message_id"], 1001)
        self.store.ready(1, reservation, 101, False, now=51)
        self.assertEqual(self.store.user_references(100)["reservations"][0]["status"], "cancelled")

    def test_matchmaking_handles_1100_players(self):
        entries = [dict(user_id=i, joined_at=i, primary_lane="top", secondary_lane=None, fill=False, duo_id=None) for i in range(1100)]
        self.assertIsNone(queue.build_teams(entries))
        for entry in entries:
            entry["fill"] = True
        self.assertEqual(len(queue.build_teams(entries)), 10)

    def test_matchmaking_does_not_hold_write_lock_and_rechecks_snapshot(self):
        self.fill()
        entered, resume = threading.Event(), threading.Event()
        original = queue.build_teams
        def delayed(entries):
            entered.set()
            self.assertTrue(resume.wait(2))
            return original(entries)
        with patch.object(queue, "build_teams", delayed), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.store.reserve, 1, self.q, 50)
            self.assertTrue(entered.wait(2))
            self.store.join(1, self.q, 100, "mid", now=51)
            resume.set()
            with self.assertRaises(queue.QueueError):
                future.result(timeout=3)
        self.assertEqual(self.store.pending(), [])
