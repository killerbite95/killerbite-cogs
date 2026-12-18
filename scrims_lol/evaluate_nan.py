"""Offline evaluation of saved model observations against annotated screenshots.

Run with ``python scrims_lol/evaluate_nan.py manifest.json``. It never makes
network requests. Each case must contain an image path relative to the manifest,
its SHA-256, three saved observations, and expected annotated fields.
"""

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path

_spec = importlib.util.spec_from_file_location("nan_consensus_offline", Path(__file__).with_name("nan_consensus.py"))
_consensus = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_consensus)


def evaluate(path):
    manifest_path = Path(path).resolve()
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
        raise ValueError("Invalid evaluation manifest")
    results = []
    identifiers = set()
    for case in data["cases"]:
        if not isinstance(case, dict) or not isinstance(case.get("id"), str) or case["id"] in identifiers:
            raise ValueError("Invalid case ID")
        identifiers.add(case["id"])
        image = (manifest_path.parent / case["image"]).resolve()
        if not image.is_relative_to(manifest_path.parent) or not image.is_file():
            raise ValueError("Image must exist within the manifest directory")
        if hashlib.sha256(image.read_bytes()).hexdigest() != case.get("sha256"):
            raise ValueError("Image hash does not match manifest")
        expected = case.get("expected")
        if not isinstance(expected, dict):
            raise ValueError("Expected annotations are required")
        actual = _consensus.consensus(case.get("observations", {}), models=case.get("models", _consensus.MODELS))
        fields = {"correct": 0, "incorrect": 0, "unresolved": 0, "unexpected": 0}

        def score(observed, target):
            if target is None:
                if observed is not None:
                    fields["unexpected"] += 1
            elif observed is None:
                fields["unresolved"] += 1
            elif observed == target:
                fields["correct"] += 1
            else:
                fields["incorrect"] += 1

        for field in ("winner", "duration_seconds"):
            if field in expected:
                score(actual.get(field), expected[field])
        for target in expected.get("players", []):
            candidates = [p for p in actual["players"] if p.get("side") == target.get("side") and isinstance(p.get("name"), str) and p["name"].casefold() == str(target.get("name", "")).casefold()]
            observed = candidates[0] if len(candidates) == 1 else {}
            for field in ("champion", "kills", "deaths", "assists", "cs", "gold"):
                if field in target:
                    score(observed.get(field), target[field])
        results.append({"id": case["id"], **fields})
    return {"cases": results, "totals": {key: sum(case[key] for case in results) for key in ("correct", "incorrect", "unresolved", "unexpected")}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", help="Path to a local evaluation manifest")
    args = parser.parse_args()
    print(json.dumps(evaluate(args.manifest), ensure_ascii=False, indent=2))
