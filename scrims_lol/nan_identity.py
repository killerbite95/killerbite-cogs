"""Conservative matching of observed names to a confirmed match lineup."""

import unicodedata


def _key(value):
    if not isinstance(value, str):
        return ""
    return unicodedata.normalize("NFKC", value).strip().casefold()


def match_observation(observation, lineup):
    """Return a unique name match, or an unresolved candidate for confirmation.

    The caller supplies only the confirmed lineup for the correct guild/match.
    Positions are hints for possible renamed accounts, never proof of identity.
    """
    if not isinstance(observation, dict) or not isinstance(lineup, list):
        raise ValueError("Invalid match observation")
    side, position = observation.get("side"), observation.get("position")
    if side not in ("blue", "red"):
        return {"user_id": None, "reason": "unknown_side", "candidate": None}
    name = _key(observation.get("name"))
    candidates = [row for row in lineup if isinstance(row, dict) and row.get("side") == side and isinstance(row.get("user_id"), int) and not isinstance(row.get("user_id"), bool) and row["user_id"] > 0]
    matching = {row["user_id"] for row in candidates if name and isinstance(row.get("names"), (list, tuple)) and any(_key(alias) == name for alias in row["names"] if isinstance(alias, str))}
    if len(matching) == 1:
        return {"user_id": next(iter(matching)), "reason": "matched_name", "candidate": None}
    if len(matching) > 1:
        return {"user_id": None, "reason": "ambiguous_name", "candidate": None}
    champion = _key(observation.get("champion"))
    champion_matches = {row["user_id"] for row in candidates if champion and isinstance(row.get("champions"), (list, tuple)) and any(_key(value) == champion for value in row["champions"] if isinstance(value, str))}
    if not name and len(champion_matches) == 1:
        return {"user_id": next(iter(champion_matches)), "reason": "matched_draft_champion", "candidate": None}
    if len(champion_matches) > 1:
        return {"user_id": None, "reason": "ambiguous_champion", "candidate": None}
    positions = {row["user_id"] for row in candidates if position and row.get("position") == position}
    hints = positions | champion_matches
    possible = next(iter(hints)) if name and len(hints) == 1 else None
    return {"user_id": None, "reason": "unrecognized_name", "candidate": possible}
