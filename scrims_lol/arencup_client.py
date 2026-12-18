"""ArenCup public API primitives; no credentials or private links are stored here."""

import asyncio
import json
import urllib.error
import urllib.parse
import urllib.request
import uuid

BASE_URL = "https://draft.arencup.com/api/public/v1"
LANES = ("top", "jungle", "mid", "adc", "support")
MAX_RESPONSE = 2 * 1024 * 1024


class ArenCupError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(f"ArenCup request failed ({code})")


def _id(value, name):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"Invalid {name}")
    text = str(value).strip()
    if not text or len(text) > 100 or any(ord(char) < 32 for char in text):
        raise ValueError(f"Invalid {name}")
    return text


def _uuid(value):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("Invalid draft ID") from exc


def build_bo1_payload(guild_id, game_id, organization_id, config_id, blue, red):
    """Construct an idempotent BO1 from explicit, already confirmed lineups."""
    guild = _id(guild_id, "guild ID")
    game = _id(game_id, "game ID")
    organization = _id(organization_id, "organization ID")
    config = _id(config_id, "config ID")
    if not guild.isascii() or not guild.isdecimal() or int(guild) <= 0 or not game.isascii() or not game.isdecimal() or int(game) <= 0:
        raise ValueError("Invalid Discord or game ID")
    team_ids, player_ids = set(), set()

    def team(data):
        if not isinstance(data, dict):
            raise ValueError("Invalid team")
        external_id = _id(data.get("externalTeamId"), "team ID")
        name = _id(data.get("name"), "team name")
        if external_id in team_ids:
            raise ValueError("Teams must be distinct")
        team_ids.add(external_id)
        players = data.get("players")
        if not isinstance(players, list) or len(players) != 5:
            raise ValueError("Each team needs five players")
        result, positions = [], set()
        for player in players:
            if not isinstance(player, dict):
                raise ValueError("Invalid player")
            uid = _id(player.get("discord_id"), "player ID")
            if not uid.isascii() or not uid.isdecimal() or int(uid) <= 0:
                raise ValueError("Invalid Discord player ID")
            display = _id(player.get("name"), "player name")
            position = player.get("position")
            if uid in player_ids or position not in LANES or position in positions:
                raise ValueError("Duplicate player or invalid position")
            player_ids.add(uid)
            positions.add(position)
            result.append({"name": display, "position": position, "externalPlayerId": f"discord:{guild}:{uid}"})
        return {"externalTeamId": external_id, "name": name, "players": result}

    payload = {"organizationId": organization, "externalSeriesId": f"discord:{guild}:game:{game}",
               "externalTournamentId": f"discord:{guild}", "name": f"Discord game {game}",
               "bestOf": 1, "draftMode": "classic", "creationMode": "all", "configId": config,
               "blueTeam": team(blue), "redTeam": team(red)}
    if any(len(payload[key]) > 100 for key in ("externalSeriesId", "externalTournamentId")):
        raise ValueError("External identity is too long")
    if any(len(p["externalPlayerId"]) > 100 for side in ("blueTeam", "redTeam") for p in payload[side]["players"]):
        raise ValueError("External player identity is too long")
    return payload


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(method, path, payload, token):
    if not isinstance(token, str) or not token or any(ord(c) < 33 or ord(c) > 126 for c in token):
        raise ArenCupError("credentials")
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE_URL + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=15) as response:
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise ArenCupError("response-too-large")
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ArenCupError("invalid-response")
            return result
    except urllib.error.HTTPError as exc:
        raise ArenCupError(exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise ArenCupError("network-or-response") from None


class ArenCupClient:
    """Credentials are requested per operation, and never included in errors."""
    def __init__(self, token_provider, transport=None):
        self._token_provider = token_provider
        self._transport = transport or self._default_transport

    @staticmethod
    async def _default_transport(method, path, payload, token):
        return await asyncio.to_thread(_request, method, path, payload, token)

    async def _call(self, method, path, payload=None):
        try:
            token = await self._token_provider()
            if not token:
                raise ArenCupError("credentials")
            return await self._transport(method, path, payload, token)
        except asyncio.CancelledError:
            raise
        except ArenCupError:
            raise
        except Exception:
            raise ArenCupError("transport") from None

    async def verify_scope(self, organization_id, tournament_id):
        await self.champion_stats(organization_id, tournament_id)
        return True

    async def champion_stats(self, organization_id, tournament_id):
        organization = _id(organization_id, "organization ID")
        tournament = urllib.parse.quote(_id(tournament_id, "tournament ID"), safe="")
        query = urllib.parse.urlencode({"organizationId": organization})
        result = await self._call("GET", f"/tournaments/{tournament}/champion-stats?{query}")
        if str(result.get("organizationId")) != organization:
            raise ArenCupError("organization-mismatch")
        return result

    async def create_bo1(self, payload):
        if payload.get("bestOf") != 1 or payload.get("creationMode") != "all" or payload.get("draftMode") != "classic":
            raise ValueError("Only idempotent classic BO1 is supported")
        return await self._call("POST", "/series", payload)

    async def get_series(self, series_id):
        return await self._call("GET", f"/series/{_uuid(series_id)}")

    async def get_draft(self, draft_id):
        return await self._call("GET", f"/drafts/{_uuid(draft_id)}")

    async def get_links(self, draft_id):
        return await self._call("GET", f"/drafts/{_uuid(draft_id)}/links")

    async def get_result(self, draft_id):
        return await self._call("GET", f"/drafts/{_uuid(draft_id)}/result")

    async def set_result(self, draft_id, winner):
        if winner not in ("blue", "red"):
            raise ValueError("Invalid winner")
        return await self._call("PUT", f"/drafts/{_uuid(draft_id)}/result", {"winner": winner})

    async def clear_result(self, draft_id):
        return await self._call("DELETE", f"/drafts/{_uuid(draft_id)}/result")


def red_token_provider(bot):
    """Use Red's global shared-token service without retaining credentials."""
    async def get_token():
        tokens = await bot.get_shared_api_tokens("arencup_draft")
        return tokens.get("api_key")
    return get_token
