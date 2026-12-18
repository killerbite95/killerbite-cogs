"""Conservative, side-effect-free consensus over untrusted model observations.

This module does not submit images or modify matches, identities or ratings.
"""

import unicodedata
from collections import Counter

MODELS = ("qwen4-35b-a3b", "gemma4", "qwen3.6")
LANES = ("top", "jungle", "mid", "adc", "support")
NUMERIC_LIMITS = {"kills": 100, "deaths": 100, "assists": 200, "cs": 2000, "gold": 500000}


def _text(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > 100 or any(ord(char) < 32 for char in value):
        return None
    return value


def _vote(values, threshold):
    if len(values) < threshold:
        return None
    counts = Counter(values)
    winners = [value for value, count in counts.items() if count >= threshold]
    return winners[0] if len(winners) == 1 else None


def sanitize_observation(data):
    """Keep only bounded, typed scoreboard fields from an untrusted response."""
    if not isinstance(data, dict):
        raise ValueError("Invalid observation")
    winner = data.get("winner")
    duration = data.get("duration_seconds")
    result = {"winner": winner if winner in ("blue", "red") else None,
              "duration_seconds": duration if isinstance(duration, int) and not isinstance(duration, bool) and 60 <= duration <= 21600 else None,
              "players": []}
    players = data.get("players")
    if isinstance(players, list) and len(players) <= 10:
        for item in players:
            if not isinstance(item, dict) or item.get("side") not in ("blue", "red"):
                continue
            position = item.get("position")
            player = {"side": item["side"], "position": position if position in LANES else None,
                      "name": _text(item.get("name")), "champion": _text(item.get("champion"))}
            for field, maximum in NUMERIC_LIMITS.items():
                value = item.get(field)
                player[field] = value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= maximum else None
            result["players"].append(player)
    usage = data.get("_usage")
    if isinstance(usage, dict):
        result["_usage"] = {key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens") if isinstance(usage.get(key), int) and not isinstance(usage[key], bool) and 0 <= usage[key] <= 10000000}
    return result


def consensus(observations, threshold=2, models=MODELS, resolver=None):
    """Return independently agreed fields; missing or ambiguous values stay null.

    A player slot is identified only by the visible side and position, not by a
    Discord user. Up to one observation per model is considered.
    """
    if not isinstance(observations, dict) or not isinstance(models, (tuple, list)) or len(models) != 3 or any(not isinstance(model, str) or not model for model in models) or len(set(models)) != 3:
        raise ValueError("Invalid model observations")
    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 2 or threshold > len(models):
        raise ValueError("Invalid consensus threshold")
    valid = {name: data for name, data in observations.items() if name in models and isinstance(data, dict)}
    winner = _vote([d.get("winner") for d in valid.values() if d.get("winner") in ("blue", "red")], threshold)
    durations = [v for d in valid.values() if isinstance((v := d.get("duration_seconds")), int) and not isinstance(v, bool) and 60 <= v <= 21600]
    groups = {}
    for data in valid.values():
        players = data.get("players")
        if not isinstance(players, list) or len(players) > 10:
            continue
        records = []
        slots = Counter((player.get("side"), player.get("position")) for player in players if isinstance(player, dict) and player.get("side") in ("blue", "red") and player.get("position") in LANES)
        for player in players:
            if not isinstance(player, dict):
                continue
            side, lane = player.get("side"), player.get("position")
            if side not in ("blue", "red") or (lane is not None and lane not in LANES):
                continue
            name, champion = _text(player.get("name")), _text(player.get("champion"))
            if not name and not champion:
                continue
            resolved = resolver(player) if resolver else None
            uid = resolved.get("user_id") if isinstance(resolved, dict) else None
            if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0:
                identity = ("user", str(uid))
            else:
                identity = ("name", unicodedata.normalize("NFKC", name).casefold()) if name else ("champion", unicodedata.normalize("NFKC", champion).casefold())
            records.append((side, lane, identity, player))
        identities = Counter((side, identity) for side, _, identity, _ in records)
        for side, lane, identity, player in records:
            if (lane is not None and slots[(side, lane)] != 1) or identities[(side, identity)] != 1:
                continue
            groups.setdefault((side, identity), []).append(player)
    result = []
    for (side, identity), votes in sorted(groups.items()):
        if len(votes) < threshold:
            continue
        row = {"side": side, "position": _vote([p["position"] for p in votes if p.get("position") in LANES], threshold)}
        names = [_text(player.get("name")) for player in votes]
        name_match = _vote([unicodedata.normalize("NFKC", value).casefold() for value in names if value], threshold)
        row["name"] = next((value for value in names if value and unicodedata.normalize("NFKC", value).casefold() == name_match), None)
        if identity[0] == "user":
            evidence = [value for value in names if value]
            row["identity"] = {"user_id": int(identity[1]), "reason": "matched_registered_identity" if evidence else "matched_draft_champion", "candidate": None, "evidence_names": evidence}
        champion_values = [_text(player.get("champion")) for player in votes]
        champion_match = _vote([unicodedata.normalize("NFKC", value).casefold() for value in champion_values if value], threshold)
        row["champion"] = next((value for value in champion_values if value and unicodedata.normalize("NFKC", value).casefold() == champion_match), None)
        for field, maximum in NUMERIC_LIMITS.items():
            values = [value for player in votes if isinstance((value := player.get(field)), int) and not isinstance(value, bool) and 0 <= value <= maximum]
            row[field] = _vote(values, threshold)
        if any(row[field] is not None for field in ("name", "champion", *NUMERIC_LIMITS)):
            result.append(row)
    return {"winner": winner, "duration_seconds": _vote(durations, threshold), "players": result}
