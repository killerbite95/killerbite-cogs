import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("nan_evaluation_test", Path(__file__).resolve().parents[1] / "scrims_lol" / "evaluate_nan.py")
evaluation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluation)


class EvaluationTests(unittest.TestCase):
    def test_hash_checked_offline_scoring(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            image = b"synthetic screenshot"
            (path / "screen.png").write_bytes(image)
            observation = {"winner": "blue", "players": [{"side": "blue", "name": "Player#EUW", "kills": 5}]}
            data = {"cases": [{"id": "case-1", "image": "screen.png", "sha256": hashlib.sha256(image).hexdigest(), "observations": {"gemma4": observation, "qwen3.6": observation}, "expected": {"winner": "blue", "players": [{"side": "blue", "name": "Player#EUW", "kills": 5, "deaths": None}]}}]}
            manifest = path / "manifest.json"
            manifest.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(evaluation.evaluate(manifest)["totals"], {"correct": 2, "incorrect": 0, "unresolved": 0, "unexpected": 0})
            (path / "screen.png").write_bytes(b"changed")
            with self.assertRaises(ValueError):
                evaluation.evaluate(manifest)
