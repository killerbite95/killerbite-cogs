import importlib.util
import json
import tempfile
import asyncio
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from test_arencup_client import api, roster
from test_queue_store import match, queue, training
from test_scrims_identity import MODULE as identity

ROOT = Path(__file__).resolve().parents[1] / "scrims_lol"
def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

store_module = load("arencup_store_test", "arencup_store.py")
coordinator_module = load("arencup_coordinator_test", "arencup_coordinator.py")


class ArenCupStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "test.db"
        training.TrainingStore(path).initialize()
        self.store = store_module.ArenCupStore(path)
        self.store.initialize()
        self.store.initialize()
        self.store.authorize_organization(123, "org-5", 999)
        lineup = [{"user_id": base + i, "side": side, "lane": lane} for side, base in (("a", 100), ("b", 200)) for i, lane in enumerate(api.LANES)]
        with self.store.transaction() as db:
            self.game = db.execute("INSERT INTO match_games(guild_id,number,status,blue_side,created_at,mode) VALUES(123,1,'playing','a',100,'scrim')").lastrowid
            db.executemany("INSERT INTO match_lineups(game_id,side,lane,user_id) VALUES(?,?,?,?)", ((self.game, p["side"], p["lane"], p["user_id"]) for p in lineup))
        self.payload = api.build_bo1_payload(123, self.game, "org-5", "standard", roster("team-a", 100), roster("team-b", 200))
        self.users = [p["user_id"] for p in lineup]
        self.client = AsyncMock()
        self.client.verify_scope.return_value = True
        self.coordinator = coordinator_module.ArenCupCoordinator(self.store, self.client)

    async def test_disabled_default_and_verified_enable(self):
        self.assertFalse(self.store.prepare(123, self.game, self.payload, self.users))
        with self.assertRaises(ValueError):
            self.store.configure(123, "org-5", "standard", True)
        with self.assertRaises(ValueError):
            await self.coordinator.enable(123, "org-5", "standard", False)
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.assertFalse(self.store.prepare(123, self.game, self.payload, self.users))
        self.store.set_mode_enabled(123, "scrim", True)
        self.store.set_mode_enabled(123, "inhouse", True)
        self.client.verify_scope.assert_awaited_once_with("org-5", "discord:123")
        self.assertTrue(self.store.prepare(123, self.game, self.payload, self.users))
        with self.assertRaises(ValueError):
            self.store.prepare(123, self.game, self.payload, self.users[:-1])

    async def test_test_matches_never_prepare_external_jobs(self):
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        with self.store.transaction() as db:
            db.execute("UPDATE match_games SET is_test=1 WHERE id=?", (self.game,))
        self.assertFalse(self.store.prepare(123, self.game, self.payload, self.users))
        self.assertFalse(self.store.capture_match(123, self.game, api.build_bo1_payload))
        self.assertIsNone(self.store.get(123, self.game))

    async def test_failed_scope_probe_never_enables(self):
        self.client.verify_scope.side_effect = api.ArenCupError(403)
        with self.assertRaises(api.ArenCupError):
            await self.coordinator.enable(123, "org-5", "standard", True)
        self.assertIsNone(self.store.settings(123))

    async def test_cannot_enable_unassigned_organization(self):
        with self.assertRaises(ValueError):
            await self.coordinator.enable(123, "other-org", "standard", True)
        self.client.verify_scope.assert_not_awaited()

    async def test_organization_mismatch_blocks_creation_and_keeps_job_pending(self):
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        self.store.set_mode_enabled(123, "inhouse", True)
        self.store.prepare(123, self.game, self.payload, self.users)
        self.client.create_bo1.return_value = {"series": {"id": "00000000-0000-4000-8000-000000000001", "organizationId": "other", "externalSeriesId": self.payload["externalSeriesId"], "bestOf": 1}, "drafts": [{"draftId": "00000000-0000-4000-8000-000000000002"}]}
        with self.assertRaises(ValueError):
            await self.coordinator.process_creation(123, self.game)
        self.assertEqual(self.store.get(123, self.game)["state"], "pending")

    async def test_rejects_unconfirmed_or_changed_lineups(self):
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        self.store.set_mode_enabled(123, "inhouse", True)
        malformed = json.loads(json.dumps(self.payload))
        malformed["blueTeam"]["players"].append(malformed["blueTeam"]["players"][0])
        with self.assertRaises(ValueError):
            self.store.prepare(123, self.game, malformed, self.users)
        local = match.MatchStore(self.store.path)
        local.staff_result(123, self.game, 999, "a", "finished")
        with self.assertRaises(ValueError):
            self.store.prepare(123, self.game, self.payload, self.users)

    async def test_inhouse_requires_the_actual_queue_to_be_enabled(self):
        queues = queue.QueueStore(self.store.path, match.MatchStore.create_inhouse_in_transaction)
        queues.initialize()
        qid = queues.create_queue(123, "Test", 55)
        for i in range(10):
            queues.join(123, qid, 300+i, api.LANES[i % 5], now=10+i)
        reservation = queues.reserve(123, qid, now=50)
        for i in range(10):
            result = queues.ready(123, reservation, 300+i, True, now=51)
        game = result["match_id"]
        lineups = queues.get_reservation(123, reservation)["players"]
        def team(side):
            return {"externalTeamId": side, "name": side, "players": [{"discord_id": p["user_id"], "name": f"P{p['user_id']}", "position": p["lane"]} for p in lineups if p["side"] == side]}
        payload = api.build_bo1_payload(123, game, "org-5", "standard", team("a"), team("b"))
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        self.store.set_mode_enabled(123, "inhouse", True)
        self.assertFalse(self.store.prepare(123, game, payload, list(range(300, 310))))
        self.store.set_queue_enabled(123, qid, True)
        self.assertTrue(self.store.prepare(123, game, payload, list(range(300, 310))))
        self.assertEqual(self.store.get(123, game)["queue_id"], qid)

    async def test_timeout_retry_preserves_snapshot_and_never_stores_links(self):
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        self.store.set_mode_enabled(123, "inhouse", True)
        self.store.prepare(123, self.game, self.payload, self.users)
        series_id, draft_id = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
        self.client.create_bo1.side_effect = [api.ArenCupError("timeout"), {"series": {"id": series_id, "organizationId": "org-5", "externalSeriesId": self.payload["externalSeriesId"], "bestOf": 1}, "drafts": [{"draftId": draft_id, "urls": {"manager": "private-secret-link"}}]}]
        with self.assertRaises(api.ArenCupError):
            await self.coordinator.process_creation(123, self.game)
        result = await self.coordinator.process_creation(123, self.game)
        self.assertEqual(result["draft_id"], draft_id)
        self.assertEqual(self.client.create_bo1.await_args_list[0].args[0], self.client.create_bo1.await_args_list[1].args[0])
        self.assertNotIn("private-secret-link", json.dumps(self.store.get(123, self.game)))
        self.assertEqual(await self.coordinator.process_creation(123, self.game), result)
        self.assertEqual(self.client.create_bo1.await_count, 2)

    async def test_disabling_during_scope_probe_prevents_creation(self):
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        self.store.prepare(123, self.game, self.payload, self.users)
        async def disable(*args):
            self.store.set_mode_enabled(123, "scrim", False)
        self.client.verify_scope.side_effect = disable
        with self.assertRaises(ValueError):
            await self.coordinator.process_creation(123, self.game)
        self.client.create_bo1.assert_not_awaited()

    async def test_cross_guild_and_delete_prevent_identity_replay(self):
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        self.store.set_mode_enabled(123, "inhouse", True)
        self.store.prepare(123, self.game, self.payload, self.users)
        self.assertIsNone(self.store.get(124, self.game))
        self.store.delete_user(100)
        job = self.store.get(123, self.game)
        self.assertEqual((job["state"], job["payload"]), ("privacy", "{}"))
        with self.assertRaises(ValueError):
            await self.coordinator.process_creation(123, self.game)

    async def test_sync_uses_local_result_and_never_treats_draft_as_authority(self):
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        self.store.set_mode_enabled(123, "inhouse", True)
        self.store.prepare(123, self.game, self.payload, self.users)
        series_id, draft_id = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
        self.client.create_bo1.return_value = {"series": {"id": series_id, "organizationId": "org-5", "externalSeriesId": self.payload["externalSeriesId"], "bestOf": 1}, "drafts": [{"draftId": draft_id}]}
        await self.coordinator.process_creation(123, self.game)
        local = match.MatchStore(self.store.path)
        local.staff_result(123, self.game, 999, "a", "confirmed")
        self.client.get_result.return_value = {"draftId": draft_id, "organizationId": "org-5", "status": "active", "winner": "red"}
        self.assertFalse(await self.coordinator.sync_local_result(123, self.game))
        self.client.set_result.assert_not_awaited()
        self.client.get_result.return_value["status"] = "completed"
        self.assertTrue(await self.coordinator.sync_local_result(123, self.game))
        self.client.set_result.assert_awaited_once_with(draft_id, "blue")
        self.client.get_result.return_value["status"] = "finalized"
        local.staff_void(123, self.game, 999, "void")
        await self.coordinator.sync_local_result(123, self.game)
        self.client.clear_result.assert_awaited_once_with(draft_id)

    async def test_older_inflight_result_cannot_overwrite_newer_sync(self):
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        self.store.set_mode_enabled(123, "inhouse", True)
        self.store.prepare(123, self.game, self.payload, self.users)
        sid, did = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
        self.client.create_bo1.return_value = {"series": {"id": sid, "organizationId": "org-5", "externalSeriesId": self.payload["externalSeriesId"], "bestOf": 1}, "drafts": [{"draftId": did}]}
        await self.coordinator.process_creation(123, self.game)
        local = match.MatchStore(self.store.path)
        local.staff_result(123, self.game, 999, "a", "first")
        state = {"winner": None}
        started, release = asyncio.Event(), asyncio.Event()
        async def get_result(_):
            return {"draftId": did, "organizationId": "org-5", "status": "completed", "winner": state["winner"]}
        async def set_result(_, winner):
            if winner == "blue":
                started.set()
                await release.wait()
            state["winner"] = winner
        self.client.get_result.side_effect = get_result
        self.client.set_result.side_effect = set_result
        first = asyncio.create_task(self.coordinator.sync_local_result(123, self.game))
        await asyncio.wait_for(started.wait(), 2)
        local.staff_result(123, self.game, 999, "b", "corrected")
        second = asyncio.create_task(self.coordinator.sync_local_result(123, self.game))
        release.set()
        self.assertFalse(await first)
        self.assertTrue(await second)
        self.assertEqual(state["winner"], "red")

    async def test_private_links_require_the_correct_captain_or_staff(self):
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        self.store.prepare(123, self.game, self.payload, self.users, captain_a=100, captain_b=200)
        sid, did = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
        self.client.create_bo1.return_value = {"series": {"id": sid, "organizationId": "org-5", "externalSeriesId": self.payload["externalSeriesId"], "bestOf": 1}, "drafts": [{"draftId": did}]}
        await self.coordinator.process_creation(123, self.game)
        self.client.get_draft.return_value = {"draft": {"id": did, "organizationId": "org-5"}}
        self.client.get_links.return_value = {"draftId": did, "links": [{"role": "blue_captain", "url": f"https://draft.arencup.com/draft/{did}?code=secret"}, {"role": "manager", "url": f"https://draft.arencup.com/draft/{did}?code=manager"}]}
        with self.assertRaises(PermissionError):
            await self.coordinator.role_link(123, self.game, 200, "blue_captain")
        with self.assertRaises(PermissionError):
            await self.coordinator.role_link(123, self.game, 100, "manager")
        self.client.get_links.assert_not_awaited()
        self.assertIn("code=secret", await self.coordinator.role_link(123, self.game, 100, "blue_captain"))
        self.assertIn("code=manager", await self.coordinator.role_link(123, self.game, 999, "manager", staff=True, staff_check=AsyncMock(return_value=True)))
        with self.assertRaises(PermissionError):
            await self.coordinator.role_link(123, self.game, 999, "manager", staff=True, staff_check=AsyncMock(return_value=False))
        self.client.get_links.return_value["links"][0]["url"] = f"https://attacker.example/draft/{did}?code=secret"
        with self.assertRaises(ValueError):
            await self.coordinator.role_link(123, self.game, 100, "blue_captain")
        self.assertNotIn("code=", json.dumps(self.store.get(123, self.game)))
        self.store.delete_user(100)
        with self.assertRaises(ValueError):
            await self.coordinator.role_link(123, self.game, 100, "blue_captain")

    async def test_repeated_cancellation_and_reload_do_not_release_inflight_lock(self):
        started, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def old():
            calls.append("old-start")
            started.set()
            await release.wait()
            calls.append("old-end")
        async def new():
            calls.append("new")
        other = coordinator_module.ArenCupCoordinator(self.store, self.client)
        first = asyncio.create_task(self.coordinator._serialized(123, self.game, old))
        await started.wait()
        first.cancel()
        await asyncio.sleep(0)
        first.cancel()
        second = asyncio.create_task(other._serialized(123, self.game, new))
        await asyncio.sleep(0)
        self.assertEqual(calls, ["old-start"])
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await first
        await second
        self.assertEqual(calls, ["old-start", "old-end", "new"])

    async def test_observation_strips_links_and_unknown_external_ids(self):
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        self.store.prepare(123, self.game, self.payload, self.users)
        sid, did = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
        self.client.create_bo1.return_value = {"series": {"id": sid, "organizationId": "org-5", "externalSeriesId": self.payload["externalSeriesId"], "bestOf": 1}, "drafts": [{"draftId": did}]}
        await self.coordinator.process_creation(123, self.game)
        self.store.save_observation(123, self.game, "finalized", {"url": "secret", "result": {"blue": {"picks": [{"championKey": "Ahri", "championName": "Ahri"}]}}, "lineup": {"blue": [{"externalPlayerId": "discord:124:100", "name": "Player"}]}})
        observation = self.store.observation(123, self.game)
        self.assertNotIn("secret", json.dumps(observation))
        self.assertNotIn("externalPlayerId", observation["data"]["lineup"]["blue"][0])
        self.assertEqual(self.store.champion_stats(123)[0]["picks"], 1)

    async def test_deleted_identity_cannot_receive_link_after_inflight_lookup(self):
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        self.store.prepare(123, self.game, self.payload, self.users, captain_a=100, captain_b=200)
        sid, did = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
        self.client.create_bo1.return_value = {"series": {"id": sid, "organizationId": "org-5", "externalSeriesId": self.payload["externalSeriesId"], "bestOf": 1}, "drafts": [{"draftId": did}]}
        await self.coordinator.process_creation(123, self.game)
        self.client.get_draft.return_value = {"draft": {"id": did, "organizationId": "org-5"}}
        async def deleted(_):
            self.store.delete_user(100)
            return {"draftId": did, "links": [{"role": "blue_captain", "url": f"https://draft.arencup.com/draft/{did}?code=secret"}]}
        self.client.get_links.side_effect = deleted
        with self.assertRaises(ValueError):
            await self.coordinator.role_link(123, self.game, 100, "blue_captain")

    async def test_link_revoked_when_mode_disabled_during_http(self):
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        self.store.prepare(123, self.game, self.payload, self.users, captain_a=100, captain_b=200)
        sid, did = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
        self.client.create_bo1.return_value = {"series": {"id": sid, "organizationId": "org-5", "externalSeriesId": self.payload["externalSeriesId"], "bestOf": 1}, "drafts": [{"draftId": did}]}
        await self.coordinator.process_creation(123, self.game)
        self.client.get_draft.return_value = {"draft": {"id": did, "organizationId": "org-5"}}
        async def disable(_):
            self.store.set_mode_enabled(123, "scrim", False)
            return {"draftId": did, "links": [{"role": "blue_captain", "url": f"https://draft.arencup.com/draft/{did}?code=secret"}]}
        self.client.get_links.side_effect = disable
        with self.assertRaises(PermissionError):
            await self.coordinator.role_link(123, self.game, 100, "blue_captain")

    async def test_representative_change_invalidates_inflight_link(self):
        scrims = training.TrainingStore(self.store.path)
        post = scrims.create_post(123, 101, 42, 1000, {}, now=100)
        encounter = scrims.match(123, post, 102, now=101)
        with self.store.transaction() as db:
            db.execute("UPDATE match_games SET encounter_id=? WHERE id=?", (encounter, self.game))
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        self.store.prepare(123, self.game, self.payload, self.users, captain_a=101, captain_b=102)
        sid, did = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
        self.client.create_bo1.return_value = {"series": {"id": sid, "organizationId": "org-5", "externalSeriesId": self.payload["externalSeriesId"], "bestOf": 1}, "drafts": [{"draftId": did}]}
        await self.coordinator.process_creation(123, self.game)
        self.client.get_draft.return_value = {"draft": {"id": did, "organizationId": "org-5"}}
        async def change(_):
            with self.store.transaction() as db:
                db.execute("UPDATE training_encounters SET captain_a=103 WHERE id=?", (encounter,))
            return {"draftId": did, "links": [{"role": "blue_captain", "url": f"https://draft.arencup.com/draft/{did}?code=secret"}]}
        self.client.get_links.side_effect = change
        with self.assertRaises(PermissionError):
            await self.coordinator.role_link(123, self.game, 101, "blue_captain")
        self.assertIn("code=secret", await self.coordinator.role_link(123, self.game, 103, "blue_captain"))

    async def test_settled_draft_wakes_only_when_local_revision_changes(self):
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        self.store.prepare(123, self.game, self.payload, self.users)
        local = match.MatchStore(self.store.path)
        local.staff_result(123, self.game, 999, "a", "first")
        with self.store.transaction() as db:
            db.execute("UPDATE arencup_jobs SET state='created',draft_status='completed' WHERE game_id=?", (self.game,))
        revision = self.store.local_result(123, self.game)["revision"]
        self.store.schedule(123, self.game, True, 100, revision)
        self.assertEqual(self.store.work_items(now=200), [])
        local.staff_result(123, self.game, 999, "b", "corrected")
        self.assertEqual(len(self.store.work_items(now=200)), 1)
        self.assertEqual(self.store.work_items(now=200, guild_ids=[999]), [])

    async def test_capture_inhouse_uses_roster_and_selects_top_captains(self):
        identity.IdentityStore(self.store.path).initialize()
        queues = queue.QueueStore(self.store.path, match.MatchStore.create_inhouse_in_transaction)
        queues.initialize()
        qid = queues.create_queue(123, "Test", 55)
        for i in range(10):
            queues.join(123, qid, 300+i, api.LANES[i % 5], now=10+i)
        reservation = queues.reserve(123, qid, now=50)
        for i in range(10):
            result = queues.ready(123, reservation, 300+i, True, now=51)
        game = result["match_id"]
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "inhouse", True)
        self.store.set_queue_enabled(123, qid, True)
        self.assertTrue(self.store.capture_match(123, game, api.build_bo1_payload))
        job = self.store.get(123, game)
        players = queues.get_reservation(123, reservation)["players"]
        for side in ("a", "b"):
            self.assertEqual(job["captain_" + side], next(p["user_id"] for p in players if p["side"] == side and p["lane"] == "top"))
        self.assertTrue(self.store.capture_match(123, game, api.build_bo1_payload))

    async def test_capture_scrim_uses_confirmed_team_sides_and_captains(self):
        identity.IdentityStore(self.store.path).initialize()
        scrims = training.TrainingStore(self.store.path)
        post = scrims.create_post(123, 101, 42, 1000, {"description": "practice"}, now=100)
        encounter = scrims.match(123, post, 102, now=101)
        game = scrims.prepare_game(123, encounter, 101, blue_side="b", now=102)
        for side, captain, base in (("a", 101, 1000), ("b", 102, 2000)):
            for index, lane in enumerate(api.LANES):
                scrims.set_slot(123, game, captain, side, lane, base + index)
        scrims.start_game(123, game, 101)
        scrims.start_game(123, game, 102)
        await self.coordinator.enable(123, "org-5", "standard", True)
        self.store.set_mode_enabled(123, "scrim", True)
        self.assertTrue(self.store.capture_match(123, game, api.build_bo1_payload))
        job = self.store.get(123, game)
        payload = json.loads(job["payload"])
        self.assertEqual((job["captain_a"], job["captain_b"]), (101, 102))
        self.assertEqual(payload["blueTeam"]["players"][0]["externalPlayerId"].split(":")[-1][0], "2")
        self.assertTrue(self.store.capture_match(123, game, api.build_bo1_payload))
