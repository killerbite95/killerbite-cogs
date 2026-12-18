"""Synthetic SQLite benchmark; never opens the bot's data directory."""

import argparse
import hashlib
import importlib.util
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "scrims_lol"
def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

training = load("benchmark_training", "training_store.py")
math = load("benchmark_math", "rating_math.py")
rating = load("benchmark_rating", "rating_store.py")
match = load("benchmark_match", "match_store.py")


def run(size, verify=False):
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "bench.db"
        training.TrainingStore(path).initialize()
        scores = rating.RatingStore(path, math.RatingRules, math.rate_match)
        scores.initialize()
        with scores.transaction() as db:
            rule = scores._rules(db, 1, 0)["id"]
            db.executemany("INSERT INTO match_games(id,guild_id,number,status,blue_side,created_at,mode,is_test,result_state,winner) VALUES(?,1,1,'finished','a',?,'inhouse',0,'confirmed',?)", ((i, i, "a" if i % 2 else "b") for i in range(1, size+1)))
            db.executemany("INSERT INTO rating_games VALUES(1,?,0,?)", ((i, rule) for i in range(1, size+1)))
            db.executemany("INSERT INTO rating_participants VALUES(?,?,?,?)", ((i, f"p{j}", "a" if j < 5 else "b", training.LANES[j % 5]) for i in range(1, size+1) for j in range(10)))
            scores.rebuild_full(db, 1, size)
        matches = match.MatchStore(path, scores)
        start = time.perf_counter()
        matches.staff_result(1, size, 999, "b" if size % 2 else "a", "benchmark")
        elapsed = (time.perf_counter() - start) * 1000
        if verify:
            def digest():
                value = hashlib.sha256()
                with scores.transaction() as db:
                    for table, order in (("rating_movements", "guild_id,scope_id,game_id,token"), ("rating_profiles", "guild_id,scope_id,token"), ("rating_checkpoints", "guild_id,scope_id,token,played_at,game_id")):
                        for row in db.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                            value.update(repr(tuple(row)).encode("utf-8"))
                return value.digest()
            expected = digest()
            scores.repair_scope(1, 0)
            if digest() != expected:
                raise AssertionError("Incremental and full replay differ")
        return elapsed


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify", action="store_true", help="compare every rating row with full replay")
    parser.add_argument("sizes", nargs="*", type=int, default=[1000, 10000])
    args = parser.parse_args()
    for size in args.sizes:
        print(f"{size} games: last-game correction {run(size, args.verify):.2f} ms" + ("; full replay identical" if args.verify else ""), flush=True)
