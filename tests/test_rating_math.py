import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("rating_math_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "rating_math.py")
import sys
rating = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = rating
spec.loader.exec_module(rating)


class RatingMathTests(unittest.TestCase):
    def setUp(self):
        self.players = [(i, "a" if i < 5 else "b") for i in range(10)]
        self.rules = rating.RatingRules()

    def test_equal_teams_and_placement_factor(self):
        changes = rating.rate_match(self.players, "a", {}, {0: 10}, self.rules)
        self.assertEqual(changes[0], 16)
        self.assertEqual(changes[1], 32)
        self.assertEqual(changes[5], -32)

    def test_underdog_gains_more(self):
        ratings = {i: 1200 if i < 5 else 800 for i in range(10)}
        changes = rating.rate_match(self.players, "b", ratings, {}, self.rules)
        self.assertGreater(changes[5], 32)
        self.assertLess(changes[0], -32)

    def test_correction_replays_later_games_in_stable_order(self):
        games = [dict(id=i, played_at=i, players=self.players, winner="a", rules=self.rules) for i in range(1, 21)]
        original, counts, history = rating.replay(list(reversed(games)))
        self.assertEqual(counts[0], 20)
        self.assertEqual(len(history), 200)
        games[0]["winner"] = "b"
        changed, changed_counts, changed_history = rating.replay(games)
        self.assertNotEqual(original[0], changed[0])
        self.assertEqual(changed_counts, counts)
        self.assertEqual([x["match_id"] for x in changed_history], [x["match_id"] for x in history])
        self.assertEqual(rating.replay(games)[0], changed)

    def test_invalid_lineup_is_rejected(self):
        with self.assertRaises(ValueError):
            rating.rate_match(self.players[:9] + [self.players[0]], "a", {}, {}, self.rules)
