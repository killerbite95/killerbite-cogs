"""Reproducible, dependency-free simulations for the initial rating policy."""

import importlib.util
import random
import sys
from pathlib import Path

path = Path(__file__).resolve().parents[1] / "scrims_lol" / "rating_math.py"
spec = importlib.util.spec_from_file_location("simulation_rating_math", path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
queue_spec = importlib.util.spec_from_file_location("simulation_queue", path.with_name("queue_store.py"))
queue_module = importlib.util.module_from_spec(queue_spec)
queue_spec.loader.exec_module(queue_module)


def simulate(seed=2026, games=1000):
    rng = random.Random(seed)
    rules = module.RatingRules()
    ratings = {i: 1000.0 for i in range(40)}
    counts = {i: 0 if i < 20 else 20 for i in range(40)}
    for _ in range(games):
        selected = rng.sample(range(40), 10)
        lineup = [(player, "a" if index < 5 else "b") for index, player in enumerate(selected)]
        changes = module.rate_match(lineup, rng.choice(("a", "b")), ratings, counts, rules)
        for player, delta in changes.items():
            ratings[player] = round(ratings[player] + delta, 6)
            counts[player] += 1
    return sum(ratings.values()) - 40000, min(ratings.values()), max(ratings.values())


def simulate_balancing(seed=2026, cases=20):
    rng = random.Random(seed)
    entries = [dict(user_id=i, joined_at=i, primary_lane=None, secondary_lane=None, fill=True, duo_id=None) for i in range(1, 11)]
    base = [dict(user_id=i, side="a" if i <= 5 else "b", lane=queue_module.LANES[(i-1) % 5]) for i in range(1, 11)]
    before = after = 0
    for _ in range(cases):
        ratings = {i: rng.randrange(600, 1601) for i in range(1, 11)}
        def difference(lineup):
            return abs(sum(ratings[p["user_id"]] * (1 if p["side"] == "a" else -1) for p in lineup)) / 5
        before += difference(base)
        after += difference(queue_module.balance_teams(base, entries, ratings))
    return before / cases, after / cases


if __name__ == "__main__":
    mixed = [(i, "a" if i < 5 else "b") for i in range(10)]
    counts = {i: 20 if i < 5 else 0 for i in range(10)}
    for winner in ("a", "b"):
        delta = module.rate_match(mixed, winner, {}, counts, module.RatingRules())
        print(f"equal teams, winner={winner}, total change={sum(delta.values()):+.1f}")
    drift, minimum, maximum = simulate()
    print(f"seed=2026, 1000 games, total drift={drift:+.3f}, range={minimum:.3f}..{maximum:.3f}")
    before, after = simulate_balancing()
    print(f"20 all-Fill cases, average team-MMR gap: {before:.2f} -> {after:.2f}")
