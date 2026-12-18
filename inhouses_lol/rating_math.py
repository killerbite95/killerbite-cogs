"""Pure, deterministic team Elo calculations; no database or Discord dependencies."""

from dataclasses import dataclass
from math import isfinite, pow


@dataclass(frozen=True)
class RatingRules:
    initial: float = 1000.0
    k: float = 32.0
    placement_k: float = 64.0
    placement_games: int = 10
    scale: float = 400.0

    def __post_init__(self):
        if (not all(isfinite(x) for x in (self.initial, self.k, self.placement_k, self.scale)) or
                not 0 <= self.initial <= 100000 or not 0 < self.k <= 1000 or
                not 0 < self.placement_k <= 1000 or not 0 <= self.placement_games <= 1000 or
                not 1 <= self.scale <= 100000):
            raise ValueError("Invalid rating rules")


def rate_match(players, winner, ratings, games, rules):
    """Return changes using the pre-match average for each side.

    ``players`` contains (player_id, side) pairs. The caller owns persistence,
    transaction boundaries and competitive eligibility.
    """
    if winner not in ("a", "b") or len(players) != 10 or len({p for p, _ in players}) != 10:
        raise ValueError("Invalid result or lineup")
    teams = {side: [player for player, assigned in players if assigned == side] for side in ("a", "b")}
    if any(len(team) != 5 for team in teams.values()):
        raise ValueError("Both teams must have five players")
    averages = {side: sum(ratings.get(p, rules.initial) for p in members) / 5 for side, members in teams.items()}
    # Clamp the exponent so malformed external inputs cannot overflow.
    exponent = max(-20.0, min(20.0, (averages["b"] - averages["a"]) / rules.scale))
    expected_a = 1.0 / (1.0 + pow(10.0, exponent))
    changes = {}
    for player, side in players:
        expected = expected_a if side == "a" else 1.0 - expected_a
        score = 1.0 if side == winner else 0.0
        factor = rules.placement_k if games.get(player, 0) < rules.placement_games else rules.k
        changes[player] = round(factor * (score - expected), 6)
    return changes


def replay(matches):
    """Recalculate a single competitive scope in stable chronological order.

    Each item contains id, played_at, players, winner and its immutable rules.
    The caller must filter invalid, test and noncompetitive games first.
    """
    ratings, games, history = {}, {}, []
    for match in sorted(matches, key=lambda row: (row["played_at"], row["id"])):
        rules = match["rules"]
        changes = rate_match(match["players"], match["winner"], ratings, games, rules)
        for player, side in match["players"]:
            before = ratings.get(player, rules.initial)
            after = round(before + changes[player], 6)
            history.append({"match_id": match["id"], "player_id": player, "side": side,
                            "before": before, "delta": changes[player], "after": after})
            ratings[player] = after
            games[player] = games.get(player, 0) + 1
    return ratings, games, history
