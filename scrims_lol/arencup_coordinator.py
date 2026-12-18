"""Draft coordination primitives, independent of Discord and Red."""

import asyncio
import json
import uuid
from collections import defaultdict
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary


_LOOP_LOCKS = WeakKeyDictionary()


class ArenCupCoordinator:
    def __init__(self, store, client):
        self.store = store
        self.client = client
    async def _serialized(self, guild_id, game_id, operation):
        # A reload can create another coordinator while an HTTP thread from the
        # previous one is still running. Share locks within the bot event loop.
        locks = _LOOP_LOCKS.setdefault(asyncio.get_running_loop(), defaultdict(asyncio.Lock))
        async with locks[(guild_id, game_id)]:
            task = asyncio.create_task(operation())
            cancelled = False
            while True:
                try:
                    result = await asyncio.shield(task)
                    break
                except asyncio.CancelledError:
                    if task.cancelled():
                        raise
                    cancelled = True
            if cancelled:
                raise asyncio.CancelledError
            return result

    async def enable(self, guild_id, organization_id, config_id, mapping_confirmed):
        """Probe token scope and require an owner-authorized organization mapping."""
        if mapping_confirmed is not True:
            raise ValueError("Organization mapping must be confirmed")
        allowed = await asyncio.to_thread(self.store.authorization, guild_id)
        if not allowed or allowed["organization_id"] != str(organization_id).strip():
            raise ValueError("Organization is not authorized for this server")
        await self.client.verify_scope(organization_id, f"discord:{guild_id}")
        await asyncio.to_thread(self.store.configure, guild_id, organization_id, config_id, True, scope_verified=True)

    async def process_creation(self, guild_id, game_id):
        return await self._serialized(guild_id, game_id, lambda: self._process_creation(guild_id, game_id))

    async def _process_creation(self, guild_id, game_id):
        job = await asyncio.to_thread(self.store.get, guild_id, game_id)
        if not job or job["state"] == "privacy":
            raise ValueError("Draft job unavailable")
        local = await asyncio.to_thread(self.store.local_result, guild_id, game_id)
        if not local or local["is_test"]:
            raise ValueError("Test matches cannot use external drafts")
        if job["state"] == "created":
            return {"series_id": job["series_id"], "draft_id": job["draft_id"]}
        config = await asyncio.to_thread(self.store.settings, guild_id, job["queue_id"], "inhouse" if job["queue_id"] is not None else "scrim")
        if not config or not config["enabled"] or config["organization_id"] != job["organization_id"]:
            raise ValueError("Draft integration is disabled or organization changed")
        payload = json.loads(job["payload"])
        await self.client.verify_scope(job["organization_id"], payload["externalTournamentId"])
        await asyncio.to_thread(self.store.mark_creation_attempt, guild_id, game_id, job["payload"])
        response = await self.client.create_bo1(payload)
        series, drafts = response.get("series"), response.get("drafts")
        if not isinstance(series, dict) or not isinstance(drafts, list) or len(drafts) != 1:
            raise ValueError("Invalid ArenCup response")
        if str(series.get("organizationId")) != job["organization_id"] or series.get("externalSeriesId") != payload["externalSeriesId"] or series.get("bestOf") != 1:
            raise ValueError("ArenCup series identity mismatch")
        try:
            series_id = str(uuid.UUID(str(series["id"])))
            draft_id = str(uuid.UUID(str(drafts[0]["draftId"])))
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise ValueError("Invalid ArenCup response") from exc
        # Never persist response URLs: captain, manager and stream links are secrets.
        await asyncio.to_thread(self.store.mark_created, guild_id, game_id, job["payload"], series_id, draft_id)
        return {"series_id": series_id, "draft_id": draft_id}

    async def sync_local_result(self, guild_id, game_id):
        return await self._serialized(guild_id, game_id, lambda: self._sync_local_result(guild_id, game_id))

    async def poll(self, guild_id, game_id):
        return await self._serialized(guild_id, game_id, lambda: self._poll(guild_id, game_id))

    async def _poll(self, guild_id, game_id):
        job = await asyncio.to_thread(self.store.get, guild_id, game_id)
        if not job or job["state"] != "created":
            raise ValueError("Draft job unavailable")
        local = await asyncio.to_thread(self.store.local_result, guild_id, game_id)
        if not local or local["is_test"]:
            raise ValueError("Test matches cannot use external drafts")
        config = await asyncio.to_thread(self.store.settings, guild_id, job["queue_id"], "inhouse" if job["queue_id"] is not None else "scrim")
        if not config or not config["enabled"] or config["organization_id"] != job["organization_id"]:
            return False
        remote = await self.client.get_result(job["draft_id"])
        if str(remote.get("organizationId")) != job["organization_id"] or str(remote.get("draftId")) != job["draft_id"]:
            raise ValueError("ArenCup organization mismatch")
        await asyncio.to_thread(self.store.save_observation, guild_id, game_id, remote.get("status"), remote)
        local = await asyncio.to_thread(self.store.local_result, guild_id, game_id)
        if local and (local["status"] == "void" or (local["status"] == "finished" and local["result_state"] == "confirmed")):
            return await self._sync_local_result(guild_id, game_id)
        return True

    async def role_link(self, guild_id, game_id, user_id, role, staff=False, staff_check=None):
        if role not in ("blue_captain", "red_captain", "manager", "stream", "spectator"):
            raise ValueError("Invalid draft role")
        return await self._serialized(guild_id, game_id, lambda: self._role_link(guild_id, game_id, user_id, role, staff, staff_check))

    async def _role_link(self, guild_id, game_id, user_id, role, staff, staff_check):
        job = await asyncio.to_thread(self.store.get, guild_id, game_id)
        if not job or job["state"] != "created":
            raise ValueError("Draft job unavailable")
        config = await asyncio.to_thread(self.store.settings, guild_id, job["queue_id"], "inhouse" if job["queue_id"] is not None else "scrim")
        if not config or not config["enabled"] or config["organization_id"] != job["organization_id"]:
            raise ValueError("Draft integration unavailable")
        local = await asyncio.to_thread(self.store.local_result, guild_id, game_id)
        if not local or local["is_test"]:
            raise ValueError("Match not available")
        blue_side = local["blue_side"]
        if role in ("blue_captain", "red_captain"):
            side = blue_side if role == "blue_captain" else ("b" if blue_side == "a" else "a")
            captains = await asyncio.to_thread(self.store.captains, guild_id, game_id)
            if not captains or user_id != captains["captain_" + side]:
                raise PermissionError("Draft link unavailable")
        elif role in ("manager", "stream") and (staff is not True or staff_check is None):
            raise PermissionError("Draft link unavailable")
        remote = await self.client.get_draft(job["draft_id"])
        draft = remote.get("draft") or {}
        if str(draft.get("id")) != job["draft_id"] or str(draft.get("organizationId")) != job["organization_id"]:
            raise ValueError("ArenCup organization mismatch")
        if draft.get("publicSeriesId") and str(draft["publicSeriesId"]) != job["series_id"]:
            raise ValueError("ArenCup series mismatch")
        response = await self.client.get_links(job["draft_id"])
        if str(response.get("draftId")) != job["draft_id"]:
            raise ValueError("ArenCup draft mismatch")
        links = response.get("links")
        if not isinstance(links, list):
            raise ValueError("Draft links unavailable")
        url = next((item.get("url") for item in links if isinstance(item, dict) and item.get("role") == role), None)
        if not isinstance(url, str):
            raise ValueError("Draft link unavailable")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname != "draft.arencup.com" or parsed.port not in (None, 443) or parsed.username or parsed.password or parsed.path.rstrip("/") != f"/draft/{job['draft_id']}" or parsed.fragment:
            raise ValueError("Invalid draft link")
        current = await asyncio.to_thread(self.store.get, guild_id, game_id)
        if not current or current["state"] != "created" or current["draft_id"] != job["draft_id"]:
            raise ValueError("Draft job changed")
        current_config = await asyncio.to_thread(self.store.settings, guild_id, current["queue_id"], "inhouse" if current["queue_id"] is not None else "scrim")
        if not current_config or not current_config["enabled"] or current_config["organization_id"] != job["organization_id"]:
            raise PermissionError("Draft link unavailable")
        if role in ("blue_captain", "red_captain"):
            captains = await asyncio.to_thread(self.store.captains, guild_id, game_id)
            if not captains or captains["captain_" + side] != user_id:
                raise PermissionError("Draft link unavailable")
        if role in ("manager", "stream") and staff_check is not None and not await staff_check():
            raise PermissionError("Draft link unavailable")
        return url

    async def _sync_local_result(self, guild_id, game_id):
        job = await asyncio.to_thread(self.store.get, guild_id, game_id)
        if not job or job["state"] != "created":
            raise ValueError("Draft job unavailable")
        config = await asyncio.to_thread(self.store.settings, guild_id, job["queue_id"], "inhouse" if job["queue_id"] is not None else "scrim")
        if not config or not config["enabled"] or config["organization_id"] != job["organization_id"]:
            raise ValueError("Draft integration is disabled or organization changed")
        local = await asyncio.to_thread(self.store.local_result, guild_id, game_id)
        if not local or local["is_test"]:
            raise ValueError("Match not available")
        void = local["status"] == "void"
        if not void and (local["status"] != "finished" or local["result_state"] != "confirmed"):
            return False
        if local["blue_side"] not in ("a", "b") or (not void and local["winner"] not in ("a", "b")):
            raise ValueError("Invalid local result")
        status = await self.client.get_result(job["draft_id"])
        if str(status.get("organizationId")) != job["organization_id"] or str(status.get("draftId")) != job["draft_id"]:
            raise ValueError("ArenCup organization mismatch")
        if status.get("status") not in ("completed", "finalized"):
            return False
        if await asyncio.to_thread(self.store.local_result, guild_id, game_id) != local:
            return False
        current = await asyncio.to_thread(self.store.settings, guild_id, job["queue_id"], "inhouse" if job["queue_id"] is not None else "scrim")
        if not current or not current["enabled"] or current["organization_id"] != job["organization_id"]:
            return False
        if void:
            if status.get("winner") is not None:
                await self.client.clear_result(job["draft_id"])
        else:
            winner = "blue" if local["winner"] == local["blue_side"] else "red"
            if status.get("winner") != winner:
                await self.client.set_result(job["draft_id"], winner)
        # A local correction may commit during the HTTP call. Keep the work
        # pending so the single per-game worker reconciles the latest revision.
        return await asyncio.to_thread(self.store.local_result, guild_id, game_id) == local
