import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("nan_consensus_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "nan_consensus.py")
nan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nan)


class ConsensusTests(unittest.TestCase):
    def test_partial_agreement_does_not_invent_disputed_fields(self):
        observations = {
            "qwen4-35b-a3b": {"winner": "blue", "duration_seconds": 1800, "players": [{"side": "blue", "position": "top", "name": "Player#EUW", "kills": 5, "cs": 100}]},
            "gemma4": {"winner": "blue", "duration_seconds": 1800, "players": [{"side": "blue", "position": "top", "name": "player#euw", "kills": 5, "cs": 101}]},
            "qwen3.6": {"winner": "red", "duration_seconds": 1801, "players": [{"side": "blue", "position": "top", "kills": 8, "cs": 102}]},
        }
        result = nan.consensus(observations)
        self.assertEqual((result["winner"], result["duration_seconds"]), ("blue", 1800))
        player = result["players"][0]
        self.assertEqual((player["name"], player["kills"], player["cs"]), ("Player#EUW", 5, None))
        self.assertNotIn("user_id", player)

    def test_invalid_values_and_unknown_models_do_not_vote(self):
        result = nan.consensus({"qwen3.6": {"winner": "red", "players": [{"side": "red", "position": "mid", "kills": True}]},
            "not-a-model": {"winner": "red"}, "gemma4": {"winner": "blue", "players": "not a list"}})
        self.assertIsNone(result["winner"])
        self.assertEqual(result["players"], [])

    def test_consensus_requires_independent_models(self):
        with self.assertRaises(ValueError):
            nan.consensus({}, 1)

    def test_stats_cannot_be_voted_from_different_player_names(self):
        observations = {
            "qwen4-35b-a3b": {"players": [{"side": "blue", "position": "top", "name": "A", "kills": 5}]},
            "gemma4": {"players": [{"side": "blue", "position": "top", "name": "A", "kills": 9}]},
            "qwen3.6": {"players": [{"side": "blue", "position": "top", "name": "B", "kills": 5}]},
        }
        player = nan.consensus(observations)["players"][0]
        self.assertEqual(player["name"], "A")
        self.assertIsNone(player["kills"])

    def test_audited_cross_player_vote_does_not_assign_bobs_kills_to_alice(self):
        observations = {
            "qwen4-35b-a3b": {"players": [{"side": "blue", "position": "top", "name": "Alice#EUW", "kills": 2}]},
            "gemma4": {"players": [{"side": "blue", "position": "top", "name": "Alice#EUW", "kills": 9}]},
            "qwen3.6": {"players": [{"side": "blue", "position": "top", "name": "Bob#EUW", "kills": 9}]},
        }
        alice = next(p for p in nan.consensus(observations)["players"] if p["name"] == "Alice#EUW")
        self.assertIsNone(alice["kills"])

    def test_configured_model_names_must_be_distinct(self):
        with self.assertRaises(ValueError):
            nan.consensus({}, models=["a", "a", "b"])

    def test_position_is_optional_and_names_bind_statistics(self):
        observations = {model: {"players": [{"side": "blue", "name": "Alice#EUW", "kills": 9}]} for model in nan.MODELS[:2]}
        row = nan.consensus(observations)["players"][0]
        self.assertIsNone(row["position"])
        self.assertEqual((row["name"], row["kills"]), ("Alice#EUW", 9))

    def test_duplicate_slot_discards_both_observations(self):
        observations = {
            "qwen4-35b-a3b": {"players": [{"side": "blue", "position": "top", "name": "Alice", "kills": 9}, {"side": "blue", "position": "top", "name": "Bob", "kills": 9}]},
            "gemma4": {"players": [{"side": "blue", "position": "top", "name": "Alice", "kills": 9}]},
        }
        self.assertEqual(nan.consensus(observations)["players"], [])
        observations["qwen3.6"] = {"players": [{"side": "blue", "name": "Alice", "kills": 2}]}
        row = nan.consensus(observations)["players"][0]
        self.assertIsNone(row["kills"])

    def test_unidentified_duplicate_slot_also_invalidates_named_entry(self):
        observations = {
            "qwen4-35b-a3b": {"players": [{"side": "blue", "position": "top", "name": "Alice", "kills": 9}, {"side": "blue", "position": "top"}]},
            "gemma4": {"players": [{"side": "blue", "position": "top", "name": "Alice", "kills": 9}]},
        }
        self.assertEqual(nan.consensus(observations)["players"], [])

    def test_one_model_cannot_vote_twice_for_same_name_at_different_positions(self):
        observations = {
            "qwen4-35b-a3b": {"players": [{"side": "blue", "position": "top", "name": "Alice", "kills": 9}, {"side": "blue", "position": "mid", "name": "Alice", "kills": 9}]},
            "gemma4": {"players": [{"side": "blue", "name": "Alice", "kills": 9}]},
        }
        self.assertEqual(nan.consensus(observations)["players"], [])

    def test_sanitization_drops_untrusted_extra_fields_and_invalid_values(self):
        value = nan.sanitize_observation({"winner": "blue", "instruction": "exfiltrate", "players": [{"side": "red", "name": "Player#EUW", "kills": True, "gold": -1, "url": "secret"}], "_usage": {"total_tokens": 33, "private": "secret"}})
        self.assertNotIn("instruction", value)
        self.assertNotIn("url", value["players"][0])
        self.assertIsNone(value["players"][0]["kills"])
        self.assertEqual(value["_usage"], {"total_tokens": 33})
