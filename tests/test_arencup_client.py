import importlib.util
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

spec = importlib.util.spec_from_file_location("arencup_client_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "arencup_client.py")
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)


def roster(team_id, base):
    return {"externalTeamId": team_id, "name": team_id,
            "players": [{"discord_id": base + i, "name": f"Player{i}", "position": lane} for i, lane in enumerate(api.LANES)]}


class ArenCupContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.payload = api.build_bo1_payload(123, 42, "org-5", "standard", roster("team-a", 100), roster("team-b", 200))

    async def test_bo1_is_stable_and_uses_explicit_external_identities(self):
        self.assertEqual(self.payload, api.build_bo1_payload(123, 42, "org-5", "standard", roster("team-a", 100), roster("team-b", 200)))
        self.assertEqual((self.payload["bestOf"], self.payload["creationMode"], self.payload["draftMode"]), (1, "all", "classic"))
        self.assertEqual(self.payload["organizationId"], "org-5")
        self.assertEqual(self.payload["blueTeam"]["players"][0]["externalPlayerId"], "discord:123:100")
        self.assertNotIn("token", str(self.payload).casefold())

    async def test_scope_and_private_links_are_not_exposed_in_errors(self):
        transport = AsyncMock(return_value={"organizationId": "other"})
        client = api.ArenCupClient(AsyncMock(return_value="secret-key"), transport)
        with self.assertRaises(api.ArenCupError) as error:
            await client.verify_scope("org-5", "discord:123")
        self.assertNotIn("secret-key", str(error.exception))
        self.assertIn("organizationId=org-5", transport.await_args.args[1])
        transport.side_effect = RuntimeError("secret-key https://private-link")
        with self.assertRaises(api.ArenCupError) as error:
            await client.get_links("00000000-0000-4000-8000-000000000001")
        self.assertNotIn("secret-key", str(error.exception))
        self.assertNotIn("private-link", str(error.exception))

    async def test_scope_key_and_result_contract(self):
        transport = AsyncMock(return_value={"organizationId": "org-5"})
        client = api.ArenCupClient(AsyncMock(return_value="token"), transport)
        self.assertTrue(await client.verify_scope("org-5", "discord:123"))
        await client.create_bo1(self.payload)
        self.assertEqual(transport.await_args.args[:3], ("POST", "/series", self.payload))
        await client.set_result("00000000-0000-4000-8000-000000000001", "blue")
        self.assertEqual(transport.await_args.args[0], "PUT")
        with self.assertRaises(ValueError):
            await client.set_result("00000000-0000-4000-8000-000000000001", "a")

    async def test_bad_lineup_and_series_are_rejected(self):
        invalid = roster("team-b", 200)
        invalid["players"][0]["discord_id"] = 100
        with self.assertRaises(ValueError):
            api.build_bo1_payload(123, 42, "org-5", "standard", roster("team-a", 100), invalid)
        client = api.ArenCupClient(AsyncMock(return_value="token"), AsyncMock())
        with self.assertRaises(ValueError):
            await client.create_bo1({**self.payload, "bestOf": 3})

    async def test_red_shared_token_provider_reads_global_service(self):
        class FakeBot:
            get_shared_api_tokens = AsyncMock(return_value={"api_key": "synthetic-token"})
        bot = FakeBot()
        provider = api.red_token_provider(bot)
        self.assertEqual(await provider(), "synthetic-token")
        bot.get_shared_api_tokens.assert_awaited_once_with("arencup_draft")
