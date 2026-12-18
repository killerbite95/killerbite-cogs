import base64
import importlib.util
import tempfile
import unittest
import asyncio
import logging
import sqlite3
import json
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from pathlib import Path
from test_queue_store import match, queue, training
from test_scrims_identity import MODULE as identity_store
from test_scrims_legacy import load_method
from test_nan_client import nan as nan_client_module

spec = importlib.util.spec_from_file_location("nan_store_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "nan_store.py")
nan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nan)
processor_spec = importlib.util.spec_from_file_location("nan_processor_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "nan_processor.py")
processor = importlib.util.module_from_spec(processor_spec)
processor_spec.loader.exec_module(processor)
consensus_spec = importlib.util.spec_from_file_location("nan_consensus_integration_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "nan_consensus.py")
consensus_module = importlib.util.module_from_spec(consensus_spec)
consensus_spec.loader.exec_module(consensus_module)
identity_spec = importlib.util.spec_from_file_location("nan_identity_integration_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "nan_identity.py")
identity_module = importlib.util.module_from_spec(identity_spec)
identity_spec.loader.exec_module(identity_module)
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=")


class NanStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "test.db"
        training.TrainingStore(path).initialize()
        self.queues = queue.QueueStore(path, match.MatchStore.create_inhouse_in_transaction)
        self.queues.initialize()
        self.store = nan.NanStore(path)
        self.store.initialize()
        self.store.initialize()

    def make_game(self, test=False):
        qid = self.queues.create_queue(123, "Test", 55, test_mode=test)
        for i in range(10):
            self.queues.join(123, qid, 300+i, ("top", "jungle", "mid", "adc", "support")[i % 5], now=10+i)
        reservation = self.queues.reserve(123, qid, now=50)
        for i in range(10):
            result = self.queues.ready(123, reservation, 300+i, True, now=51)
        return qid, result["match_id"]

    def test_disabled_default_deduplication_and_guild_isolation(self):
        qid, game = self.make_game()
        with self.assertRaises(ValueError):
            self.store.enqueue(123, game, 300, PNG)
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        first = self.store.enqueue(123, game, 300, PNG)
        self.assertEqual(first, self.store.enqueue(123, game, 300, PNG))
        with self.assertRaises(ValueError):
            self.store.enqueue(124, game, 300, PNG)
        with self.assertRaises(ValueError):
            self.store.enqueue(123, game, 999, PNG)
        with self.assertRaises(ValueError):
            self.store.enqueue(123, game, 300, b"not-image")

    def test_test_mode_never_queues_and_policy_requires_explicit_fallback_limit(self):
        qid, game = self.make_game(test=True)
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        with self.assertRaises(ValueError):
            self.store.enqueue(123, game, 300, PNG)
        with self.assertRaises(ValueError):
            self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 10, True, 0)

    def test_old_scrim_player_cannot_submit_to_previous_game_from_shared_thread(self):
        scrims = training.TrainingStore(self.store.path)
        post = scrims.create_post(123, 101, 42, 1000, {}, now=100)
        encounter = scrims.match(123, post, 102, now=101)
        scrims.set_thread(123, encounter, 789)
        first = scrims.prepare_game(123, encounter, 101, now=102)
        lanes = ("top", "jungle", "mid", "adc", "support")
        for side, captain, base in (("a", 101, 1000), ("b", 102, 2000)):
            for index, lane in enumerate(lanes):
                scrims.set_slot(123, first, captain, side, lane, base + index)
        scrims.start_game(123, first, 101)
        scrims.start_game(123, first, 102)
        match.MatchStore(self.store.path).staff_result(123, first, 999, "a", "finished")
        proposal = scrims.propose(123, encounter, 101, int(time.time()) + 500)
        scrims.respond(123, proposal, 102, True)
        second = scrims.history(123, encounter)[-1]["id"]
        for side, captain, base in (("a", 101, 3000), ("b", 102, 4000)):
            for index, lane in enumerate(lanes):
                scrims.set_slot(123, second, captain, side, lane, base + index)
        scrims.start_game(123, second, 101)
        scrims.start_game(123, second, 102)
        self.store.configure_guild(123, True, True, False)
        self.assertIsNone(self.store.eligible_thread(123, 789, 1000))
        self.assertEqual(self.store.eligible_thread(123, 789, 3000), second)

    def test_screenshot_limits_do_not_break_deduplication(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        first = self.store.enqueue(123, game, 300, PNG, now=10)
        for index in range(1, 10):
            self.store.enqueue(123, game, 300, PNG + bytes([index]), now=10)
        self.assertEqual(self.store.enqueue(123, game, 300, PNG, now=10), first)
        with self.assertRaises(ValueError):
            self.store.enqueue(123, game, 300, PNG + b"extra", now=10)

    def test_deleting_any_participant_redacts_image(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG)
        self.store.delete_user(301)
        with self.store.transaction() as db:
            row = db.execute("SELECT status,image,actor_id FROM nan_jobs WHERE id=?", (job,)).fetchone()
            self.assertEqual(tuple(row), ("privacy", b"", 0))

    def test_multiple_attachments_are_linked_and_redacted_without_touching_manual_photos(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        url1 = "https://cdn.discordapp.com/attachments/789/456/one.png"
        url2 = "https://cdn.discordapp.com/attachments/789/456/two.png"
        first = self.store.enqueue(123, game, 300, PNG, 10, 789, 456, url1)
        self.assertEqual(first, self.store.enqueue(123, game, 300, PNG, 10, 789, 456, url1))
        self.store.enqueue(123, game, 300, PNG + b"2", 10, 789, 456, url2)
        matches = match.MatchStore(self.store.path)
        matches.add_photo(123, game, 300, 789, 999, "https://example.test/manual.png")
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM match_photos WHERE game_id=?", (game,)).fetchone()[0], 3)
        self.store.delete_user(301)
        with self.store.transaction() as db:
            urls = [row[0] for row in db.execute("SELECT url FROM match_photos WHERE game_id=?", (game,))]
            self.assertEqual(urls, ["https://example.test/manual.png"])

    def test_owner_deletion_disables_global_policy(self):
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, True, 1, 30, False, True)
        self.store.delete_user(99)
        with self.store.transaction() as db:
            row = db.execute("SELECT owner_id,allowed_until,fallback_enabled,primary_daily_limit FROM nan_policy").fetchone()
            self.assertEqual(tuple(row), (0, 0, 0, 0))

    def test_only_bot_owner_can_change_global_policy(self):
        policy = load_method("nan_policy", {"_": lambda text: text, "time": time})
        cog = SimpleNamespace(bot=SimpleNamespace(owner_ids={99}), _reply=AsyncMock(), _identity_call=AsyncMock(), nan_store=self.store, _nan_kick=lambda: None)
        ctx = SimpleNamespace(author=SimpleNamespace(id=42))
        asyncio.run(policy(cog, ctx, 1, 3))
        cog._identity_call.assert_not_awaited()

    def test_version_one_upgrade_preserves_guild_settings(self):
        self.store.configure_guild(123, True, True, False)
        with self.store.transaction() as db:
            db.execute("DROP TABLE nan_request_leases")
            db.execute("DROP TABLE nan_identity_rejections")
            db.execute("DROP TABLE nan_job_photos")
            db.execute("DROP TABLE nan_policy_events")
            db.execute("DROP TABLE nan_primary_reservations")
            db.execute("ALTER TABLE nan_policy DROP COLUMN primary_daily_limit")
            db.execute("ALTER TABLE nan_policy DROP COLUMN allow_other_models")
            db.execute("ALTER TABLE nan_policy DROP COLUMN billing_authorized")
            db.execute("ALTER TABLE nan_config DROP COLUMN auto_propose")
            db.execute("ALTER TABLE nan_jobs DROP COLUMN error_code")
            db.execute("ALTER TABLE nan_jobs DROP COLUMN models_snapshot")
            db.execute("ALTER TABLE nan_jobs DROP COLUMN running_pid")
            db.execute("UPDATE nan_schema SET version=1")
        self.store.initialize()
        self.store.initialize()
        self.assertEqual(self.store.guild_settings(123), {"enabled": 1, "scrims": 1, "inhouses": 0, "auto_propose": 0})

    def test_match_duration_migration_preserves_existing_game(self):
        _, game = self.make_game()
        with self.store.transaction() as db:
            db.execute("ALTER TABLE match_games DROP COLUMN duration_seconds")
            db.execute("UPDATE training_schema SET version=5")
        training.TrainingStore(self.store.path).initialize()
        training.TrainingStore(self.store.path).initialize()
        with self.store.transaction() as db:
            row = db.execute("SELECT id,status,duration_seconds FROM match_games WHERE id=?", (game,)).fetchone()
            self.assertEqual(tuple(row), (game, "playing", None))

    def test_jobs_claim_only_with_explicit_unexpired_owner_policy(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        self.assertIsNone(self.store.claim(job, now=10))
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, primary_daily_limit=30)
        self.assertIsNone(self.store.claim(job, now=11))
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, primary_daily_limit=30, billing_authorized=True)
        self.assertIsNone(self.store.claim(job, now=101))
        claimed = self.store.claim(job, now=11)
        self.assertEqual(claimed["models"], ["qwen4-35b-a3b", "gemma4", "qwen3.6"])
        self.assertIsNone(self.store.claim(job, now=11))

    def test_alternative_primary_models_require_owner_opt_in_and_cannot_use_fallback(self):
        with self.assertRaises(ValueError):
            self.store.configure_policy(99, ["qwen3.8-flash", "gemma4", "qwen3.6"], 100, primary_daily_limit=30, billing_authorized=True)
        self.store.configure_policy(99, ["qwen3.8-flash", "gemma4", "qwen3.6"], 100, primary_daily_limit=30, allow_other_models=True)
        with self.assertRaises(ValueError):
            self.store.configure_policy(99, ["deepseek-v4-flash", "gemma4", "qwen3.6"], 100, primary_daily_limit=30, allow_other_models=True)

    def test_primary_budget_counts_all_three_requests_before_any_call(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        first = self.store.enqueue(123, game, 300, PNG, now=10)
        second = self.store.enqueue(123, game, 300, PNG + b"2", now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 200000, primary_daily_limit=3, billing_authorized=True)
        self.assertIsNotNone(self.store.claim(first, now=11))
        self.assertIsNone(self.store.claim(second, now=11))
        self.assertIsNotNone(self.store.claim(second, now=86401))

    def test_primary_authorization_rechecks_budget_and_utc_day(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        models = ["qwen4-35b-a3b", "gemma4", "qwen3.6"]
        self.store.configure_policy(99, models, 200000, primary_daily_limit=3, billing_authorized=True)
        self.assertIsNotNone(self.store.claim(job, now=86399))
        self.assertTrue(self.store.still_authorized(job, models, now=86399))
        self.assertFalse(self.store.still_authorized(job, models, now=86400))
        self.store.configure_policy(99, models, 200000, primary_daily_limit=0, billing_authorized=True)
        self.assertFalse(self.store.still_authorized(job, models, now=86399))

    def test_primary_budget_is_global_across_guilds(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        first = self.store.enqueue(123, game, 300, PNG, now=10)
        other_queue = self.queues.create_queue(124, "Other", 56)
        for i in range(10):
            self.queues.join(124, other_queue, 400+i, ("top", "jungle", "mid", "adc", "support")[i % 5], now=10+i)
        reservation = self.queues.reserve(124, other_queue, now=50)
        for i in range(10):
            result = self.queues.ready(124, reservation, 400+i, True, now=51)
        self.store.configure_guild(124, True, False, True)
        self.store.configure_queue(124, other_queue, True)
        second = self.store.enqueue(124, result["match_id"], 400, PNG, now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, primary_daily_limit=3, billing_authorized=True)
        self.assertIsNotNone(self.store.claim(first, now=11))
        self.assertIsNone(self.store.claim(second, now=11))

    def test_paid_fallback_cannot_repeat_after_restart(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        first = self.store.enqueue(123, game, 300, PNG, now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, True, 1, 30, False, True)
        self.assertIsNotNone(self.store.claim(first, now=11))
        self.assertTrue(self.store.reserve_fallback(first, now=11))
        with self.store.transaction() as db:
            db.execute("UPDATE nan_jobs SET running_pid=0 WHERE id=?", (first,))
        self.store.recover_running()
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT status FROM nan_jobs WHERE id=?", (first,)).fetchone()[0], "failed")
        self.assertTrue(self.store.retry(123, first))
        self.assertIsNotNone(self.store.claim(first, now=12))
        self.assertFalse(self.store.reserve_fallback(first, now=12))

    def test_paid_budget_is_shared_across_jobs(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        first = self.store.enqueue(123, game, 300, PNG, now=10)
        second = self.store.enqueue(123, game, 300, PNG + b"2", now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, True, 1, 30, False, True)
        self.assertIsNotNone(self.store.claim(first, now=11))
        self.assertIsNotNone(self.store.claim(second, now=11))
        self.assertTrue(self.store.reserve_fallback(first, now=11))
        self.assertFalse(self.store.reserve_fallback(second, now=11))

    def test_paid_authorization_is_rechecked_after_reservation(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        models = ["qwen4-35b-a3b", "gemma4", "qwen3.6"]
        self.store.configure_policy(99, models, 100, True, 1, 30, False, True)
        self.assertIsNotNone(self.store.claim(job, now=11))
        self.assertTrue(self.store.reserve_fallback(job, now=11))
        self.assertTrue(self.store.still_authorized(job, models, now=11, paid=True))
        self.store.configure_policy(99, models, 100, False, 0, 30, False, True)
        self.assertFalse(self.store.still_authorized(job, models, now=11, paid=True))

    def test_paid_budget_reservation_is_atomic_under_concurrency(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        first = self.store.enqueue(123, game, 300, PNG, now=10)
        second = self.store.enqueue(123, game, 300, PNG + b"2", now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, True, 1, 30, False, True)
        self.assertIsNotNone(self.store.claim(first, now=11))
        self.assertIsNotNone(self.store.claim(second, now=11))
        with ThreadPoolExecutor(max_workers=2) as pool:
            reservations = list(pool.map(lambda job: self.store.reserve_fallback(job, now=11), (first, second)))
        self.assertEqual(sum(reservations), 1)

    def test_request_leases_limit_concurrency_and_survive_same_process_reload(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, primary_daily_limit=30, billing_authorized=True)
        self.assertIsNotNone(self.store.claim(job, now=11))
        for token in ("one", "two", "three"):
            self.assertTrue(self.store.acquire_lease(job, token))
        self.store.recover_running()
        self.assertFalse(self.store.acquire_lease(job, "four"))
        self.store.release_lease("one")
        self.assertTrue(self.store.acquire_lease(job, "four"))

    def test_paid_fallback_is_reserved_before_call_and_never_automatically_retried(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, True, 1, 30, False, True)
        self.assertIsNotNone(self.store.claim(job, now=11))
        self.assertTrue(self.store.reserve_fallback(job, now=11))
        self.assertFalse(self.store.reserve_fallback(job, now=11))
        self.assertTrue(self.store.fail(job, retryable=True, now=12))
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT status FROM nan_jobs WHERE id=?", (job,)).fetchone()[0], "failed")

    def test_processor_runs_three_models_concurrently_and_persists_consensus(self):
        qid, game = self.make_game()
        profiles = identity_store.IdentityStore(self.store.path)
        profiles.initialize()
        profiles.add_account(123, 300, "Player#EUW", primary=True)
        with self.store.transaction() as db:
            side = db.execute("SELECT side FROM match_lineups WHERE game_id=? AND user_id=300", (game,)).fetchone()[0]
        color = "blue" if side == "a" else "red"
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, primary_daily_limit=30, billing_authorized=True)
        class FakeError(Exception):
            retryable = False
        class FakeClient:
            async def verify_models(self, models):
                return None
            def __init__(self):
                self.started = []
                self.ready = asyncio.Event()
            async def analyze(self, model, image, *, authorized):
                self.started.append(model)
                if len(self.started) == 3:
                    self.ready.set()
                await asyncio.wait_for(self.ready.wait(), 2)
                return {"winner": "blue", "players": [{"side": color, "name": "Player#EUW", "kills": 7}]}
        client = FakeClient()
        worker = processor.NanProcessor(self.store, client, consensus_module.consensus, FakeError, identity_matcher=identity_module.match_observation)
        self.assertTrue(asyncio.run(worker.process(job, now=11)))
        self.assertEqual(len(client.started), 3)
        with self.store.transaction() as db:
            row = db.execute("SELECT status,result,image FROM nan_jobs WHERE id=?", (job,)).fetchone()
            self.assertEqual(row["status"], "done")
            self.assertIn('"winner":"blue"', row["result"])
            self.assertEqual(row["image"], b"")
        matches = match.MatchStore(self.store.path)
        recognized = self.store.result_for_participant(123, job, 300)
        self.assertEqual(recognized["result"]["players"][0]["identity"]["user_id"], 300)
        self.assertEqual(recognized["result"]["players"][0]["kills"], 7)
        self.assertEqual(self.store.apply_stats(123, job, 300), 1)
        self.assertEqual(self.store.apply_stats(123, job, 300), 0)
        proposal = asyncio.run(worker.propose_result(123, job, 300, matches))
        self.assertEqual(self.store.apply_stats(123, job, 300), 0)
        with self.store.transaction() as db:
            game_row = db.execute("SELECT status,result_state,proposed_side FROM match_games WHERE id=?", (game,)).fetchone()
            opposing = db.execute("SELECT user_id FROM match_lineups WHERE game_id=? AND side!=? LIMIT 1", (game, game_row["proposed_side"])).fetchone()[0]
        self.assertEqual((game_row["status"], game_row["result_state"]), ("playing", "pending"))
        matches.respond(123, game, opposing, proposal, True)
        self.assertEqual(self.store.apply_stats(123, job, 300), 0)
        matches.staff_result(123, game, 999, "b", "corrected")
        with self.assertRaises(ValueError):
            self.store.apply_stats(123, job, 300)
        with self.assertRaises(match.MatchError):
            asyncio.run(worker.propose_result(123, job, 300, matches))

    def test_paid_fallback_is_suggestion_not_automatic_consensus(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, True, 1, 30, False, True)
        class FakeError(Exception):
            code, retryable = 503, True
        class FakeClient:
            async def verify_models(self, models):
                return None
            async def analyze(self, model, image, *, authorized):
                if model != "deepseek-v4-flash":
                    raise FakeError()
                return {"winner": "red", "players": [{"side": "blue", "name": "Player#EUW", "kills": 9, "champion": "Ahri"}]}
        worker = processor.NanProcessor(self.store, FakeClient(), consensus_module.consensus, FakeError, sanitizer=consensus_module.sanitize_observation)
        self.assertTrue(asyncio.run(worker.process(job, now=11)))
        result = self.store.result_for_participant(123, job, 300)["result"]
        self.assertIsNone(result["winner"])
        self.assertEqual(result["fallback_winner"], "red")
        self.assertEqual(result["fallback_suggestion"]["players"][0]["kills"], 9)
        self.assertEqual(self.store.apply_stats(123, job, 300), 0)
        with self.assertRaises(ValueError):
            asyncio.run(worker.propose_result(123, job, 300, match.MatchStore(self.store.path)))

    def test_partial_errors_and_empty_responses_use_fallback_without_winner(self):
        qid, game = self.make_game()
        identity_store.IdentityStore(self.store.path).initialize()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, True, 1, 30, False, True)
        class FakeError(Exception):
            code, retryable = 503, True
        class FakeClient:
            async def verify_models(self, models): pass
            async def analyze(self, model, image, *, authorized):
                if model == "deepseek-v4-flash":
                    return {"players": [{"side": "red", "champion": "Ahri", "kills": 5}]}
                if model == "qwen3.6": raise FakeError()
                return {"players": []}
        worker = processor.NanProcessor(self.store, FakeClient(), consensus_module.consensus, FakeError, identity_matcher=identity_module.match_observation, sanitizer=consensus_module.sanitize_observation)
        self.assertTrue(asyncio.run(worker.process(job, now=11)))
        result = asyncio.run(worker.rematch(123, job, 300))["result"]
        self.assertIsNone(result["winner"])
        self.assertEqual(result["fallback_suggestion"]["players"][0]["kills"], 5)
        self.assertEqual(self.store.apply_stats(123, job, 300), 0)

    def test_partial_errors_and_disagreement_do_not_start_paid_fallback(self):
        qid, game = self.make_game()
        for index, responses in enumerate((
            {"qwen4-35b-a3b": {"winner": "blue"}, "gemma4": None, "qwen3.6": None},
            {"qwen4-35b-a3b": {"winner": "blue"}, "gemma4": {"winner": "red"}, "qwen3.6": {"winner": None}},
            {"qwen4-35b-a3b": {"winner": "blue"}, "gemma4": {"winner": "red"}, "qwen3.6": {"winner": "blue"}},
        )):
            with self.subTest(responses=responses):
                self.store.configure_guild(123, True, False, True, auto_propose=True)
                self.store.configure_queue(123, qid, True)
                job = self.store.enqueue(123, game, 300, PNG + bytes([index]), now=10)
                self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, True, 10, 300, False, True)
                class FakeError(Exception):
                    code, retryable = 503, True
                class FakeClient:
                    def __init__(self): self.models = []
                    async def verify_models(self, models): pass
                    async def analyze(self, model, image, *, authorized):
                        self.models.append(model)
                        if model == "deepseek-v4-flash": raise AssertionError("fallback must not run")
                        if responses[model] is None: raise FakeError()
                        return responses[model]
                client = FakeClient()
                worker = processor.NanProcessor(self.store, client, consensus_module.consensus, FakeError, sanitizer=consensus_module.sanitize_observation)
                self.assertTrue(asyncio.run(worker.process(job, now=11)))
                result = self.store.result_for_participant(123, job, 300)["result"]
                self.assertTrue(result["primary_suggestions"])
                self.assertTrue(result["requires_manual_review"])
                self.assertFalse(self.store.auto_propose_allowed(job, now=11))
                self.assertNotIn("deepseek-v4-flash", client.models)

    def test_conflicting_identity_prevents_auto_proposal_without_paid_fallback(self):
        qid, game = self.make_game()
        profiles = identity_store.IdentityStore(self.store.path)
        profiles.initialize()
        lineup = self.store.identity_context(123, game)
        alice = next(row for row in lineup if row["user_id"] == 300)
        bob = next(row for row in lineup if row["side"] == alice["side"] and row["user_id"] != 300)
        profiles.add_account(123, 300, "Alice#EUW", primary=True)
        profiles.add_account(123, bob["user_id"], "Bob#EUW", primary=True)
        self.store.configure_guild(123, True, False, True, auto_propose=True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, True, 1, 30, False, True)
        class FakeError(Exception):
            code, retryable = 503, True
        class FakeClient:
            def __init__(self): self.models = []
            async def verify_models(self, models): pass
            async def analyze(self, model, image, *, authorized):
                self.models.append(model)
                if model == "deepseek-v4-flash": raise AssertionError("paid fallback must not run")
                name = "Bob#EUW" if model == "qwen3.6" else "Alice#EUW"
                return {"winner": "blue", "players": [{"side": alice["side"], "position": "top", "name": name, "kills": 2}]}
        client = FakeClient()
        worker = processor.NanProcessor(self.store, client, consensus_module.consensus, FakeError, identity_matcher=identity_module.match_observation, sanitizer=consensus_module.sanitize_observation)
        self.assertTrue(asyncio.run(worker.process(job, now=11)))
        result = self.store.result_for_participant(123, job, 300)["result"]
        self.assertEqual(result["winner"], "blue")
        self.assertTrue(result["requires_manual_review"])
        self.assertFalse(self.store.auto_propose_allowed(job, now=11))
        self.assertNotIn("deepseek-v4-flash", client.models)

    def test_auth_failure_does_not_trigger_paid_fallback(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, True, 1, 30, False, True)
        class FakeError(Exception):
            code, retryable = 401, False
        class FakeClient:
            async def verify_models(self, models):
                return None
            def __init__(self):
                self.models = []
            async def analyze(self, model, image, *, authorized):
                self.models.append(model)
                raise FakeError()
        client = FakeClient()
        worker = processor.NanProcessor(self.store, client, consensus_module.consensus, FakeError)
        self.assertFalse(asyncio.run(worker.process(job, now=11)))
        self.assertNotIn("deepseek-v4-flash", client.models)
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM nan_paid_reservations").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT status,error_code FROM nan_jobs WHERE id=?", (job,)).fetchone()[:], ("failed", "401"))

    def test_model_catalog_failure_never_sends_image(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, True, 1, 30, False, True)
        class FakeError(Exception):
            code, retryable = "model-capabilities", False
        class FakeClient:
            def __init__(self):
                self.analyze = AsyncMock()
            async def verify_models(self, models):
                raise FakeError()
        client = FakeClient()
        worker = processor.NanProcessor(self.store, client, consensus_module.consensus, FakeError)
        self.assertFalse(asyncio.run(worker.process(job, now=11)))
        client.analyze.assert_not_awaited()
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT status FROM nan_jobs WHERE id=?", (job,)).fetchone()[0], "failed")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM nan_paid_reservations").fetchone()[0], 0)

    def test_empty_recognition_remains_recoverable(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, primary_daily_limit=30, billing_authorized=True)
        class FakeError(Exception):
            retryable = False
        class FakeClient:
            async def verify_models(self, models):
                return None
            async def analyze(self, model, image, *, authorized):
                return {"players": []}
        worker = processor.NanProcessor(self.store, FakeClient(), consensus_module.consensus, FakeError)
        self.assertFalse(asyncio.run(worker.process(job, now=11)))
        with self.store.transaction() as db:
            row = db.execute("SELECT status,error_code,image FROM nan_jobs WHERE id=?", (job,)).fetchone()
            self.assertEqual((row["status"], row["error_code"], row["image"]), ("failed", "no-useful-data", PNG))

    def test_cancelled_http_keeps_leases_until_threads_finish(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        models = ["qwen4-35b-a3b", "gemma4", "qwen3.6"]
        self.store.configure_policy(99, models, 100, primary_daily_limit=30, billing_authorized=True)
        catalog = {"data": [{"id": model, "supports_vision": True, "supports_response_schema": True, "supports_none_reasoning_effort": True} for model in models]}
        started, release, lock = threading.Event(), threading.Event(), threading.Lock()
        running = []
        def fake_request(payload, token):
            with lock:
                running.append(payload["model"])
                if len(running) == 3:
                    started.set()
            release.wait(5)
            return {"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}
        async def exercise():
            client = nan_client_module.NanClient(AsyncMock(return_value="synthetic"), models_transport=AsyncMock(return_value=catalog))
            worker = processor.NanProcessor(self.store, client, consensus_module.consensus, nan_client_module.NanError)
            with patch.object(nan_client_module, "_request", fake_request):
                task = asyncio.create_task(worker.process(job, now=11))
                self.assertTrue(await asyncio.to_thread(started.wait, 3))
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                self.store.recover_running()
                with self.store.transaction() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM nan_request_leases").fetchone()[0], 3)
                    self.assertEqual(db.execute("SELECT status FROM nan_jobs WHERE id=?", (job,)).fetchone()[0], "running")
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                with self.store.transaction() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM nan_request_leases").fetchone()[0], 0)
                    self.assertEqual(db.execute("SELECT status FROM nan_jobs WHERE id=?", (job,)).fetchone()[0], "failed")
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM nan_call_usage WHERE job_id=? AND status='unknown'", (job,)).fetchone()[0], 3)
        asyncio.run(exercise())

    def test_usage_ledger_records_each_attempt_and_unknown_is_not_retried(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, primary_daily_limit=30, billing_authorized=True)
        self.assertIsNotNone(self.store.claim(job, now=11))
        self.assertTrue(self.store.acquire_lease(job, "one"))
        self.assertTrue(self.store.acquire_lease(job, "two"))
        self.assertTrue(self.store.begin_call(job, "one", "gemma4", now=11))
        self.assertTrue(self.store.begin_call(job, "two", "qwen3.6", now=11))
        self.assertTrue(self.store.record_call_usage("one", {"prompt_tokens": 30, "completion_tokens": 5, "total_tokens": 35}))
        self.assertFalse(self.store.record_call_usage("two", {"total_tokens": True}))
        self.assertEqual(self.store.usage(now=12)["call_ledger"], {"calls": 2, "unknown": 1, "prompt_tokens": 30, "completion_tokens": 5, "total_tokens": 35})
        self.store.fail(job, retryable=True, now=12)
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT status FROM nan_jobs WHERE id=?", (job,)).fetchone()[0], "failed")

    def test_provider_usage_snapshot_is_persisted_without_credentials(self):
        self.store.record_provider_usage({"allowance": 100, "used": 2.5, "remaining": 97.5, "pack_credits": 0}, now=12)
        with self.store.transaction() as db:
            row = db.execute("SELECT observed_at,allowance,used,remaining,pack_credits FROM nan_provider_usage").fetchone()
            self.assertEqual(tuple(row), (12, 100, 2.5, 97.5, 0))

    def test_deletion_during_analysis_does_not_restore_private_data(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        models = ["qwen4-35b-a3b", "gemma4", "qwen3.6"]
        self.store.configure_policy(99, models, 100, primary_daily_limit=30, billing_authorized=True)
        class FakeError(Exception):
            retryable = False
        async def exercise():
            started, release = asyncio.Event(), asyncio.Event()
            class FakeClient:
                async def verify_models(self, selected):
                    return None
                async def analyze(self, model, image, *, authorized):
                    started.set()
                    await release.wait()
                    return {"winner": "blue", "players": []}
            worker = processor.NanProcessor(self.store, FakeClient(), consensus_module.consensus, FakeError)
            task = asyncio.create_task(worker.process(job, now=11))
            await asyncio.wait_for(started.wait(), 2)
            self.store.delete_user(300)
            release.set()
            self.assertFalse(await task)
        asyncio.run(exercise())
        with self.store.transaction() as db:
            row = db.execute("SELECT status,image,result,observations FROM nan_jobs WHERE id=?", (job,)).fetchone()
            self.assertEqual(tuple(row), ("privacy", b"", None, None))

    def test_owner_revocation_during_catalog_probe_prevents_image_calls(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        models = ["qwen4-35b-a3b", "gemma4", "qwen3.6"]
        self.store.configure_policy(99, models, 100, True, 1, 30, False, True)
        store = self.store
        class FakeError(Exception):
            retryable = False
        class FakeClient:
            def __init__(self):
                self.analyze = AsyncMock()
            async def verify_models(self, selected):
                store.configure_policy(99, models, 100, False, 0, 0, False, False)
        client = FakeClient()
        worker = processor.NanProcessor(self.store, client, consensus_module.consensus, FakeError)
        self.assertFalse(asyncio.run(worker.process(job, now=11)))
        client.analyze.assert_not_awaited()

    def test_analysis_finishing_after_staff_result_cannot_override_it(self):
        qid, game = self.make_game()
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, primary_daily_limit=30, billing_authorized=True)
        class FakeError(Exception):
            retryable = False
        class FakeClient:
            async def verify_models(self, models):
                return None
            async def analyze(self, model, image, *, authorized):
                return {"winner": "blue", "players": []}
        worker = processor.NanProcessor(self.store, FakeClient(), consensus_module.consensus, FakeError)
        matches = match.MatchStore(self.store.path)
        matches.staff_result(123, game, 999, "b", "manual correction")
        self.assertTrue(asyncio.run(worker.process(job, now=11)))
        with self.assertRaises(match.MatchError):
            asyncio.run(worker.propose_result(123, job, 300, matches))
        self.assertEqual(matches.get_match(123, game)["winner"], "b")

    def test_simulated_discord_attachment_to_confirmed_result(self):
        qid, game = self.make_game()
        profiles = identity_store.IdentityStore(self.store.path)
        profiles.initialize()
        profiles.add_account(123, 300, "Player#EUW", primary=True)
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, primary_daily_limit=30, billing_authorized=True)
        with self.store.transaction() as db:
            reservation = db.execute("SELECT id FROM inhouse_reservations WHERE guild_id=123 AND match_id=?", (game,)).fetchone()[0]
            side = db.execute("SELECT side FROM match_lineups WHERE game_id=? AND user_id=300", (game,)).fetchone()[0]
        self.queues.set_lobby(123, reservation, 789)
        color = "blue" if side == "a" else "red"
        channel = SimpleNamespace(id=789, send=AsyncMock())
        attachment = SimpleNamespace(size=len(PNG), content_type="image/png", url="https://cdn.discordapp.com/attachments/789/456/screen.png", read=AsyncMock(return_value=PNG))
        message = SimpleNamespace(id=456, guild=SimpleNamespace(id=123), author=SimpleNamespace(id=300, bot=False), channel=channel, attachments=[attachment])
        async def call(function, *args):
            return function(*args)
        kicks = []
        cog = SimpleNamespace(bot=SimpleNamespace(cog_disabled_in_guild=AsyncMock(return_value=False)), nan_store=self.store, _identity_call=call, _nan_kick=lambda: kicks.append(True))
        listener = load_method("on_message", {"asyncio": asyncio, "sqlite3": sqlite3, "discord": SimpleNamespace(HTTPException=RuntimeError), "log": logging.getLogger(__name__), "_": lambda text: text, "nan_image_type": nan_client_module.image_type})
        asyncio.run(listener(cog, message))
        self.assertEqual(len(kicks), 1)
        with self.store.transaction() as db:
            job = db.execute("SELECT id FROM nan_jobs WHERE game_id=?", (game,)).fetchone()[0]
            self.assertEqual(db.execute("SELECT COUNT(*) FROM match_photos WHERE game_id=?", (game,)).fetchone()[0], 1)
        models = ["qwen4-35b-a3b", "gemma4", "qwen3.6"]
        catalog = {"data": [{"id": model, "supports_vision": True, "supports_response_schema": True, "supports_none_reasoning_effort": True} for model in models]}
        async def fake_transport(payload, token):
            self.assertEqual(token, "synthetic-token")
            image_url = payload["messages"][0]["content"][1]["image_url"]["url"]
            self.assertEqual(base64.b64decode(image_url.split(",", 1)[1]), PNG)
            content = {"winner": "blue", "duration_seconds": 1800, "players": [{"side": color, "name": "Player#EUW", "kills": 7, "deaths": 2, "assists": 3, "cs": 155, "gold": 12000}]}
            return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(content)}}], "usage": {"total_tokens": 30}}
        client = nan_client_module.NanClient(AsyncMock(return_value="synthetic-token"), fake_transport, AsyncMock(return_value=catalog))
        worker = processor.NanProcessor(self.store, client, consensus_module.consensus, nan_client_module.NanError, identity_matcher=identity_module.match_observation, sanitizer=consensus_module.sanitize_observation)
        self.assertTrue(asyncio.run(worker.process(job, now=11)))
        self.assertEqual(self.store.apply_stats(123, job, 300), 1)
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT duration_seconds FROM match_games WHERE id=?", (game,)).fetchone()[0], 1800)
        matches = match.MatchStore(self.store.path)
        proposal = asyncio.run(worker.propose_result(123, job, 300, matches))
        with self.store.transaction() as db:
            opposite = db.execute("SELECT user_id FROM match_lineups WHERE game_id=? AND side!=? LIMIT 1", (game, side)).fetchone()[0]
        matches.respond(123, game, opposite, proposal, True)
        summary = matches.player_stats_summary(123, 300, "inhouse")
        self.assertEqual((summary["games_with_kda"], summary["kills"], summary["deaths"], summary["assists"], summary["cs"], summary["gold"]), (1, 7, 2, 3, 155, 12000))
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT result_state FROM match_games WHERE id=?", (game,)).fetchone()[0], "confirmed")

    def test_identity_context_uses_only_registered_draft_external_ids(self):
        qid, game = self.make_game()
        profiles = identity_store.IdentityStore(self.store.path)
        profiles.initialize()
        with self.store.transaction() as db:
            slot = db.execute("SELECT side,lane FROM match_lineups WHERE game_id=? AND user_id=300", (game,)).fetchone()
            color = "blue" if slot["side"] == "a" else "red"
            draft = {"lineup": {color: [{"externalPlayerId": "discord:123:300", "name": "Player#EUW", "position": slot["lane"]}]}, "teams": {color: {"picks": [{"championName": "Ahri", "finalPosition": slot["lane"]}]}}}
            db.execute("CREATE TABLE arencup_observations(guild_id INTEGER,game_id INTEGER,draft_status TEXT,payload TEXT)")
            db.execute("INSERT INTO arencup_observations VALUES(?,?,?,?)", (123, game, "completed", json.dumps(draft)))
        lineup = self.store.identity_context(123, game)
        self.assertEqual(identity_module.match_observation({"side": color, "champion": "Ahri"}, lineup)["user_id"], 300)
        self.assertEqual(identity_module.match_observation({"side": color, "name": "Player#EUW"}, lineup)["user_id"], 300)
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, primary_daily_limit=30, billing_authorized=True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        class FakeError(Exception):
            retryable = False
        class FakeClient:
            async def verify_models(self, models):
                return None
            async def analyze(self, model, image, *, authorized):
                return {"players": [{"side": color, "champion": "Ahri", "kills": 4}]}
        worker = processor.NanProcessor(self.store, FakeClient(), consensus_module.consensus, FakeError, identity_matcher=identity_module.match_observation)
        self.assertTrue(asyncio.run(worker.process(job, now=11)))
        self.assertEqual(self.store.apply_stats(123, job, 300), 1)

    def test_player_can_reject_suspected_riot_name_without_assignment(self):
        qid, game = self.make_game()
        identity_store.IdentityStore(self.store.path).initialize()
        with self.store.transaction() as db:
            slot = db.execute("SELECT side,lane FROM match_lineups WHERE game_id=? AND user_id=300", (game,)).fetchone()
        color = "blue" if slot["side"] == "a" else "red"
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, primary_daily_limit=30, billing_authorized=True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        class FakeError(Exception):
            retryable = False
        class FakeClient:
            async def verify_models(self, models):
                return None
            async def analyze(self, model, image, *, authorized):
                return {"players": [{"side": color, "position": slot["lane"], "name": "New#EUW", "kills": 4}]}
        worker = processor.NanProcessor(self.store, FakeClient(), consensus_module.consensus, FakeError, identity_matcher=identity_module.match_observation)
        self.assertTrue(asyncio.run(worker.process(job, now=11)))
        result = self.store.result_for_participant(123, job, 300)["result"]
        self.assertEqual(result["players"][0]["identity"]["candidate"], 300)
        self.assertEqual(self.store.reject_candidates(123, job, 300), 1)
        result = asyncio.run(worker.rematch(123, job, 300))["result"]
        self.assertEqual(result["players"][0]["identity"]["reason"], "rejected")
        self.assertEqual(self.store.apply_stats(123, job, 300), 0)

    def test_registered_alternative_names_converge_before_statistical_consensus(self):
        qid, game = self.make_game()
        profiles = identity_store.IdentityStore(self.store.path)
        profiles.initialize()
        profiles.add_account(123, 300, "Main#EUW", primary=True)
        profiles.add_account(123, 300, "Alt#EUW")
        with self.store.transaction() as db:
            side = db.execute("SELECT side FROM match_lineups WHERE game_id=? AND user_id=300", (game,)).fetchone()[0]
        color = "blue" if side == "a" else "red"
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, primary_daily_limit=30, billing_authorized=True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        class FakeError(Exception):
            retryable = False
        class FakeClient:
            async def verify_models(self, models):
                return None
            async def analyze(self, model, image, *, authorized):
                if model == "qwen3.6":
                    return {"players": []}
                name = "Main#EUW" if model == "qwen4-35b-a3b" else "Alt#EUW"
                return {"players": [{"side": color, "name": name, "kills": 7}]}
        worker = processor.NanProcessor(self.store, FakeClient(), consensus_module.consensus, FakeError, identity_matcher=identity_module.match_observation)
        self.assertTrue(asyncio.run(worker.process(job, now=11)))
        row = self.store.result_for_participant(123, job, 300)["result"]["players"][0]
        self.assertIsNone(row["name"])
        self.assertEqual((row["identity"]["user_id"], row["kills"]), (300, 7))
        self.assertEqual(self.store.apply_stats(123, job, 300), 1)

    def test_confirmed_alternative_account_rematches_saved_observations(self):
        qid, game = self.make_game()
        profiles = identity_store.IdentityStore(self.store.path)
        profiles.initialize()
        with self.store.transaction() as db:
            slot = db.execute("SELECT side,lane FROM match_lineups WHERE game_id=? AND user_id=300", (game,)).fetchone()
        color = "blue" if slot["side"] == "a" else "red"
        self.store.configure_guild(123, True, False, True)
        self.store.configure_queue(123, qid, True)
        self.store.configure_policy(99, ["qwen4-35b-a3b", "gemma4", "qwen3.6"], 100, primary_daily_limit=30, billing_authorized=True)
        job = self.store.enqueue(123, game, 300, PNG, now=10)
        class FakeError(Exception):
            retryable = False
        class FakeClient:
            async def verify_models(self, models):
                return None
            async def analyze(self, model, image, *, authorized):
                return {"players": [{"side": color, "position": slot["lane"], "name": "New#EUW", "kills": 4}]}
        worker = processor.NanProcessor(self.store, FakeClient(), consensus_module.consensus, FakeError, identity_matcher=identity_module.match_observation)
        self.assertTrue(asyncio.run(worker.process(job, now=11)))
        self.assertIsNone(self.store.result_for_participant(123, job, 300)["result"]["players"][0]["identity"]["user_id"])
        profiles.add_account(123, 300, "New#EUW")
        result = asyncio.run(worker.rematch(123, job, 300))["result"]
        self.assertEqual(result["players"][0]["identity"]["user_id"], 300)
        self.assertEqual(self.store.apply_stats(123, job, 300), 1)

    def test_riot_name_without_tag_is_used_only_when_unique_on_team(self):
        _, game = self.make_game()
        profiles = identity_store.IdentityStore(self.store.path)
        profiles.initialize()
        with self.store.transaction() as db:
            side = db.execute("SELECT side FROM match_lineups WHERE game_id=? AND user_id=300", (game,)).fetchone()[0]
            other = db.execute("SELECT user_id FROM match_lineups WHERE game_id=? AND side=? AND user_id!=300 LIMIT 1", (game, side)).fetchone()[0]
        color = "blue" if side == "a" else "red"
        profiles.add_account(123, 300, "Shared#EUW")
        found = identity_module.match_observation({"side": color, "name": "Shared"}, self.store.identity_context(123, game))
        self.assertEqual(found["user_id"], 300)
        profiles.add_account(123, other, "Shared#NA")
        ambiguous = identity_module.match_observation({"side": color, "name": "Shared"}, self.store.identity_context(123, game))
        self.assertIsNone(ambiguous["user_id"])
