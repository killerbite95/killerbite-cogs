import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("nan_identity_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "nan_identity.py")
identity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(identity)
processor_spec = importlib.util.spec_from_file_location("nan_disagreement_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "nan_processor.py")
processor = importlib.util.module_from_spec(processor_spec)
processor_spec.loader.exec_module(processor)


class IdentityMatchingTests(unittest.TestCase):
    def setUp(self):
        self.lineup = [
            {"user_id": 1, "side": "blue", "position": "top", "names": ["Ａbc#EUW", "Old#EUW", "alias"]},
            {"user_id": 2, "side": "blue", "position": "mid", "names": ["Other#EUW", "alias"]},
            {"user_id": 3, "side": "red", "position": "top", "names": ["ABC#EUW"]},
        ]

    def test_registered_accounts_and_normalization_are_scoped_by_team(self):
        found = identity.match_observation({"side": "blue", "name": "Abc#euw", "position": "mid"}, self.lineup)
        self.assertEqual(found["user_id"], 1)
        self.assertEqual(identity.match_observation({"side": "blue", "name": "old#euw"}, self.lineup)["user_id"], 1)

    def test_ambiguous_names_and_positions_are_not_assigned(self):
        self.assertIsNone(identity.match_observation({"side": "blue", "name": "alias", "position": "top"}, self.lineup)["user_id"])
        renamed = identity.match_observation({"side": "blue", "name": "New#EUW", "position": "top"}, self.lineup)
        self.assertIsNone(renamed["user_id"])
        self.assertEqual(renamed["candidate"], 1)

    def test_missing_name_is_not_a_rename_suggestion(self):
        self.assertIsNone(identity.match_observation({"side": "blue", "position": "top"}, self.lineup)["candidate"])

    def test_draft_champion_can_identify_or_suggest_but_not_rename(self):
        self.lineup[0]["champions"] = ["Ahri"]
        by_draft = identity.match_observation({"side": "blue", "champion": "Ahri"}, self.lineup)
        self.assertEqual(by_draft["user_id"], 1)
        renamed = identity.match_observation({"side": "blue", "name": "New#EUW", "champion": "Ahri"}, self.lineup)
        self.assertEqual((renamed["user_id"], renamed["candidate"]), (None, 1))
        self.lineup[1]["champions"] = ["Ahri"]
        self.assertIsNone(identity.match_observation({"side": "blue", "champion": "Ahri"}, self.lineup)["user_id"])

    def test_identity_disagreements_require_review_but_registered_aliases_do_not(self):
        resolve = lambda player: identity.match_observation(player, self.lineup)
        def row(name, side="blue", position="top"):
            return {"side": side, "position": position, "name": name, "kills": 2}
        def observations(*players):
            return {str(i): {"winner": "blue", "players": [player]} for i, player in enumerate(players)}
        self.assertTrue(processor._disagrees(observations(row("Abc#EUW"), row("Abc#EUW"), row("Other#EUW")), resolve))
        self.assertFalse(processor._disagrees(observations(row("Abc#EUW"), row("Old#EUW")), resolve))
        self.assertTrue(processor._disagrees(observations(row("Abc#EUW"), row("Abc#EUW", side="red")), resolve))
        self.assertTrue(processor._disagrees(observations(row("alias"), row("alias")), resolve))
        self.assertTrue(processor._disagrees(observations(row("Abc#EUW"), row("New#EUW")), resolve))
        self.assertTrue(processor._disagrees(observations(row("Abc#EUW", position=None), row("Other#EUW", position=None)), resolve))
