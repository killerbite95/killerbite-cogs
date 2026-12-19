"""Optional voice rooms; match and result operations do not depend on Discord voice."""

import asyncio
import logging
import sqlite3

import discord

from .voice_store import VoiceError

log = logging.getLogger("red.killerbite-cogs.inhouses_lol.voice")


class VoiceIntegration:
    def _schedule_voice(self, guild, game_id):
        key = (guild.id, game_id)
        current = self._voice_tasks.get(key)
        if current is not None and not current.done():
            return
        task = asyncio.create_task(self._voice_reconcile(guild, game_id))
        self._voice_tasks[key] = task
        def finish(completed):
            if self._voice_tasks.get(key) is completed:
                self._voice_tasks.pop(key, None)
            if not completed.cancelled() and completed.exception() is not None:
                log.warning("Voice task failed for match %s (%s)", game_id, type(completed.exception()).__name__)
        task.add_done_callback(finish)

    async def _voice_reconcile(self, guild, game_id):
        try:
            async with self._voice_locks[(guild.id, game_id)]:
                session = await self._identity_call(self.voice.session, guild.id, game_id)
                if session is None:
                    return
                game = await self._identity_call(self.matches.get_match, guild.id, game_id)
                if game["status"] == "playing":
                    await self._voice_open(guild, game_id, session)
                else:
                    await self._voice_cleanup(guild, game_id, session)
        except asyncio.CancelledError:
            raise
        except (VoiceError, ValueError, sqlite3.Error, discord.HTTPException, asyncio.TimeoutError) as exc:
            log.warning("Voice reconciliation failed for match %s (%s)", game_id, type(exc).__name__)

    async def _voice_open(self, guild, game_id, session):
        if not getattr(getattr(self.bot, "intents", None), "voice_states", False):
            log.warning("Voice state intent is unavailable; voice automation was skipped")
            return
        category = guild.get_channel(session["category_id"])
        if not isinstance(category, discord.CategoryChannel) or category.guild.id != guild.id:
            return
        reservation = await self._identity_call(self.queues.reservation_by_match, guild.id, game_id)
        if not reservation:
            return
        reservation = await self._identity_call(self.queues.get_reservation, guild.id, reservation["id"])
        teams = {side: [] for side in ('a', 'b')}
        for player in reservation["players"]:
            member = guild.get_member(player["user_id"]) if player["user_id"] else None
            if member is None:
                return
            teams[player["side"]].append(member)
        if any(len(team) != 5 for team in teams.values()):
            return
        for side in ('a', 'b'):
            game = await self._identity_call(self.matches.get_match, guild.id, game_id)
            if game["status"] != "playing":
                break
            name = await self._identity_call(self.voice.claim, guild.id, game_id, side)
            if name is None:
                continue
            overwrites = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False, connect=False),
                guild.me: discord.PermissionOverwrite(view_channel=True, connect=True, manage_channels=True),
            }
            for member in teams[side]:
                overwrites[member] = discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)
            try:
                channel = await asyncio.wait_for(guild.create_voice_channel(name, category=category, overwrites=overwrites, reason="Inhouse team voice"), timeout=15)
                try:
                    await self._identity_call(self.voice.complete, guild.id, game_id, side, name, channel.id)
                except (VoiceError, sqlite3.Error):
                    try:
                        await channel.delete(reason="Unrecorded Inhouse voice room")
                    except discord.HTTPException:
                        log.warning("Could not clean up an unrecorded voice room")
                    raise
            except (discord.HTTPException, asyncio.TimeoutError):
                await self._identity_call(self.voice.uncertain, guild.id, game_id, side, name)
                log.warning("Voice room creation could not be confirmed for match %s", game_id)
        session = await self._identity_call(self.voice.session, guild.id, game_id)
        game = await self._identity_call(self.matches.get_match, guild.id, game_id)
        if game["status"] != "playing":
            await self._voice_cleanup(guild, game_id, session)
            return
        rooms = {room["side"]: room for room in session["rooms"] if room["state"] == "active"}
        if len(rooms) != 2:
            return
        config = await self._identity_call(self.voice.config, guild.id)
        if not config or not config["enabled"] or config["category_id"] != session["category_id"]:
            return
        if not await self._identity_call(self.voice.claim_movement, guild.id, game_id):
            if not session["lobby_synced"]:
                latest = await self._identity_call(self.queues.reservation_by_match, guild.id, game_id)
                if latest and latest["lobby_thread_id"] and await self._inhouse_refresh_lobby(guild, latest["id"]):
                    await self._identity_call(self.voice.mark_lobby_synced, guild.id, game_id)
            return
        if session["waiting_id"]:
            for side, members in teams.items():
                channel = guild.get_channel(rooms[side]["channel_id"])
                if channel is None:
                    continue
                for member in members:
                    state = getattr(member, "voice", None)
                    if not state or not state.channel or state.channel.id != session["waiting_id"]:
                        continue
                    game = await self._identity_call(self.matches.get_match, guild.id, game_id)
                    if game["status"] != "playing":
                        await self._voice_cleanup(guild, game_id, session)
                        return
                    config = await self._identity_call(self.voice.config, guild.id)
                    if not config or not config["enabled"] or config["category_id"] != session["category_id"]:
                        return
                    try:
                        await asyncio.wait_for(member.move_to(channel, reason="Inhouse teams"), timeout=15)
                    except (discord.HTTPException, asyncio.TimeoutError):
                        log.warning("Could not move an Inhouse participant to voice")
        latest = await self._identity_call(self.queues.reservation_by_match, guild.id, game_id)
        if latest and latest["lobby_thread_id"] and await self._inhouse_refresh_lobby(guild, latest["id"]):
            await self._identity_call(self.voice.mark_lobby_synced, guild.id, game_id)

    async def _voice_cleanup(self, guild, game_id, session):
        if not getattr(getattr(self.bot, "intents", None), "voice_states", False):
            log.warning("Voice state intent is unavailable; voice rooms require review")
            return
        waiting = guild.get_channel(session["waiting_id"]) if session["waiting_id"] else None
        reservation = await self._identity_call(self.queues.reservation_by_match, guild.id, game_id)
        full = await self._identity_call(self.queues.get_reservation, guild.id, reservation["id"]) if reservation else None
        players = {p["user_id"] for p in full["players"] if p["user_id"]} if full else set()
        changed = False
        for room in session["rooms"]:
            if room["state"] != "active" or not room["channel_id"]:
                continue
            try:
                channel = guild.get_channel(room["channel_id"])
                if channel is None:
                    channel = await guild.fetch_channel(room["channel_id"])
                if channel.guild.id != guild.id or channel.name != room["name"] or channel.category_id != session["category_id"]:
                    log.warning("Voice room changed and requires manual review for match %s", game_id)
                    continue
                for member in list(channel.members):
                    if waiting is not None and member.id in players and getattr(member, "voice", None) and member.voice.channel and member.voice.channel.id == channel.id:
                        try:
                            await asyncio.wait_for(member.move_to(waiting, reason="Inhouse finished"), timeout=15)
                        except (discord.HTTPException, asyncio.TimeoutError):
                            log.warning("Could not move an Inhouse participant from voice")
                if channel.members:
                    continue
                await asyncio.wait_for(channel.delete(reason="Inhouse finished"), timeout=15)
            except discord.NotFound:
                pass
            except (discord.HTTPException, asyncio.TimeoutError):
                log.warning("Could not remove an Inhouse voice room")
                continue
            await self._identity_call(self.voice.mark_deleted, guild.id, game_id, room["side"], room["channel_id"])
            changed = True
        if changed and reservation and reservation["lobby_thread_id"]:
            await self._inhouse_refresh_lobby(guild, reservation["id"])

    async def _voice_revoke_user(self, user_id):
        rooms = await self._identity_call(self.voice.user_rooms, user_id)
        for room in rooms:
            if room["channel_id"] is None:
                raise VoiceError("Could not verify an uncertain voice room")
            if not getattr(getattr(self.bot, "intents", None), "voice_states", False):
                raise VoiceError("Could not verify voice access")
            guild = self.bot.get_guild(room["guild_id"])
            if guild is None:
                raise VoiceError("Could not verify voice access")
            try:
                channel = guild.get_channel(room["channel_id"]) or await guild.fetch_channel(room["channel_id"])
                target = next((item for item in channel.overwrites if getattr(item, "id", None) == user_id), None)
                if target is not None:
                    await channel.set_permissions(target, overwrite=None, reason="Inhouse data removal")
                member = guild.get_member(user_id)
                if member and member.voice and member.voice.channel and member.voice.channel.id == channel.id:
                    await member.move_to(None, reason="Inhouse data removal")
            except discord.NotFound:
                continue
            except discord.HTTPException:
                raise VoiceError("Could not revoke voice access") from None
